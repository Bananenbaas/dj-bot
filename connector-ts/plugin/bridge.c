/*
 * dj-bot bridge: TeamSpeak 3 client plugin dat audio en events via TCP
 * uitwisselt met de dj-bot core.
 *
 * Frame-formaat (beide richtingen): [type:1][lengte:4 big-endian][payload]
 *   core -> plugin: 0x00 AUTH (token), 0x10 COMMAND (tekst, velden gescheiden door \t),
 *                   0x11 AUDIO_OUT (PCM s16le 48 kHz mono), 0x12 AUDIO_CLEAR
 *   plugin -> core: 0x01 EVENT (JSON), 0x02 VOICE ([clid:2 LE][PCM s16le 48 kHz mono])
 */
#include <errno.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <pthread.h>
#include <semaphore.h>
#include <signal.h>
#include <stdarg.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

#include "teamspeak/public_definitions.h"
#include "teamspeak/public_errors.h"
#include "teamspeak/public_rare_definitions.h"
#include "ts3_functions.h"
#include "plugin_definitions.h"

#define PLUGIN_API_VERSION 26
#define EXPORT __attribute__((visibility("default")))

#define DEVICE_ID "djbot"
#define SAMPLE_RATE 48000
#define FRAME_SAMPLES 960 /* 20 ms */
#define OUT_CAPACITY (SAMPLE_RATE * 180) /* 3 minuten audio-buffer */
#define QUEUE_MAX_BYTES (8 * 1024 * 1024)
#define TAIL_FRAMES 10

enum { F_AUTH = 0x00, F_EVENT = 0x01, F_VOICE = 0x02, F_COMMAND = 0x10, F_AUDIO_OUT = 0x11, F_AUDIO_CLEAR = 0x12 };

static struct TS3Functions ts3;
static atomic_int running;
static atomic_ullong active_sch;
static atomic_int devices_open;

static int bridge_port = 7600;
static char bridge_token[256];

/* ---------- logging ---------- */

static void logf_(enum LogLevel lvl, const char* fmt, ...)
{
    char buf[1024];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(buf, sizeof buf, fmt, ap);
    va_end(ap);
    fprintf(stderr, "[djbot-bridge] %s\n", buf);
    if (ts3.logMessage)
        ts3.logMessage(buf, lvl, "djbot-bridge", 0);
}

/* ---------- uitgaande frame-queue (plugin -> core) ---------- */

struct frame {
    struct frame* next;
    uint8_t       type;
    uint32_t      len;
    uint8_t       data[];
};

static pthread_mutex_t q_lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t  q_cond = PTHREAD_COND_INITIALIZER;
static struct frame *  q_head, *q_tail;
static size_t          q_bytes;
static atomic_int      core_connected;

static void queue_push(uint8_t type, const void* a, uint32_t alen, const void* b, uint32_t blen)
{
    if (!atomic_load(&core_connected))
        return;
    uint32_t      len = alen + blen;
    struct frame* f   = malloc(sizeof *f + len);
    if (!f)
        return;
    f->next = NULL;
    f->type = type;
    f->len  = len;
    if (alen)
        memcpy(f->data, a, alen);
    if (blen)
        memcpy(f->data + alen, b, blen);

    pthread_mutex_lock(&q_lock);
    /* Audio mag wegvallen als de core achterloopt; events nooit. */
    if (type == F_VOICE && q_bytes + len > QUEUE_MAX_BYTES) {
        pthread_mutex_unlock(&q_lock);
        free(f);
        return;
    }
    if (q_tail)
        q_tail->next = f;
    else
        q_head = f;
    q_tail = f;
    q_bytes += len;
    pthread_cond_signal(&q_cond);
    pthread_mutex_unlock(&q_lock);
}

static void queue_clear(void)
{
    pthread_mutex_lock(&q_lock);
    struct frame* f = q_head;
    while (f) {
        struct frame* n = f->next;
        free(f);
        f = n;
    }
    q_head = q_tail = NULL;
    q_bytes         = 0;
    pthread_mutex_unlock(&q_lock);
}

/* ---------- JSON-helpers ---------- */

struct sbuf {
    char*  p;
    size_t len, cap;
};

static void sb_put(struct sbuf* s, const char* str, size_t n)
{
    if (s->len + n + 1 > s->cap) {
        size_t cap = s->cap ? s->cap : 256;
        while (s->len + n + 1 > cap)
            cap *= 2;
        char* np = realloc(s->p, cap);
        if (!np)
            return;
        s->p   = np;
        s->cap = cap;
    }
    memcpy(s->p + s->len, str, n);
    s->len += n;
    s->p[s->len] = 0;
}

static void sb_printf(struct sbuf* s, const char* fmt, ...)
{
    char    buf[512];
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(buf, sizeof buf, fmt, ap);
    va_end(ap);
    if (n > 0)
        sb_put(s, buf, (size_t)n < sizeof buf ? (size_t)n : sizeof buf - 1);
}

static void sb_jstr(struct sbuf* s, const char* str)
{
    sb_put(s, "\"", 1);
    for (const unsigned char* c = (const unsigned char*)(str ? str : ""); *c; c++) {
        if (*c == '"' || *c == '\\') {
            char e[2] = {'\\', (char)*c};
            sb_put(s, e, 2);
        } else if (*c < 0x20) {
            char e[8];
            snprintf(e, sizeof e, "\\u%04x", *c);
            sb_put(s, e, 6);
        } else {
            sb_put(s, (const char*)c, 1);
        }
    }
    sb_put(s, "\"", 1);
}

static void emit(struct sbuf* s)
{
    if (s->p)
        queue_push(F_EVENT, s->p, (uint32_t)s->len, NULL, 0);
    free(s->p);
}

static char* client_str(uint64 sch, anyID clid, size_t flag)
{
    char* v = NULL;
    if (ts3.getClientVariableAsString(sch, clid, flag, &v) != ERROR_ok)
        return NULL;
    return v;
}

static void sb_client(struct sbuf* s, uint64 sch, anyID clid)
{
    char*  uid  = client_str(sch, clid, CLIENT_UNIQUE_IDENTIFIER);
    char*  nick = client_str(sch, clid, CLIENT_NICKNAME);
    uint64 ch   = 0;
    ts3.getChannelOfClient(sch, clid, &ch);
    sb_printf(s, "{\"clid\":%u,\"uid\":", (unsigned)clid);
    sb_jstr(s, uid);
    sb_put(s, ",\"nick\":", 8);
    sb_jstr(s, nick);
    int away = 0;
    ts3.getClientVariableAsInt(sch, clid, CLIENT_AWAY, &away);
    sb_printf(s, ",\"channel\":%llu,\"away\":%d}", (unsigned long long)ch, away ? 1 : 0);
    if (uid)
        ts3.freeMemory(uid);
    if (nick)
        ts3.freeMemory(nick);
}

static void emit_ready(uint64 sch)
{
    anyID  me = 0;
    uint64 ch = 0;
    ts3.getClientID(sch, &me);
    ts3.getChannelOfClient(sch, me, &ch);
    struct sbuf s = {0};
    sb_printf(&s, "{\"ev\":\"ready\",\"clid\":%u,\"channel\":%llu}", (unsigned)me, (unsigned long long)ch);
    emit(&s);
}

static void emit_clients(uint64 sch)
{
    anyID* list = NULL;
    if (ts3.getClientList(sch, &list) != ERROR_ok)
        return;
    struct sbuf s = {0};
    sb_printf(&s, "{\"ev\":\"clients\",\"list\":[");
    for (int i = 0; list[i]; i++) {
        if (i)
            sb_put(&s, ",", 1);
        sb_client(&s, sch, list[i]);
    }
    sb_put(&s, "]}", 2);
    ts3.freeMemory(list);
    emit(&s);
}

static void emit_channels(uint64 sch)
{
    uint64* list = NULL;
    if (ts3.getChannelList(sch, &list) != ERROR_ok)
        return;
    struct sbuf s = {0};
    sb_printf(&s, "{\"ev\":\"channels\",\"list\":[");
    for (int i = 0; list[i]; i++) {
        char* name = NULL;
        ts3.getChannelVariableAsString(sch, list[i], CHANNEL_NAME, &name);
        if (i)
            sb_put(&s, ",", 1);
        sb_printf(&s, "{\"id\":%llu,\"name\":", (unsigned long long)list[i]);
        sb_jstr(&s, name);
        sb_put(&s, "}", 1);
        if (name)
            ts3.freeMemory(name);
    }
    sb_put(&s, "]}", 2);
    ts3.freeMemory(list);
    emit(&s);
}

/* ---------- audio-uitvoer (core -> TeamSpeak) ---------- */

static pthread_mutex_t out_lock = PTHREAD_MUTEX_INITIALIZER;
static int16_t*        out_buf;
static size_t          out_r, out_w, out_n;

static void out_write(const int16_t* pcm, size_t n)
{
    pthread_mutex_lock(&out_lock);
    for (size_t i = 0; i < n && out_n < OUT_CAPACITY; i++) {
        out_buf[out_w] = pcm[i];
        out_w          = (out_w + 1) % OUT_CAPACITY;
        out_n++;
    }
    pthread_mutex_unlock(&out_lock);
}

static size_t out_read(int16_t* dst, size_t n)
{
    pthread_mutex_lock(&out_lock);
    size_t got = n < out_n ? n : out_n;
    for (size_t i = 0; i < got; i++) {
        dst[i] = out_buf[out_r];
        out_r  = (out_r + 1) % OUT_CAPACITY;
    }
    out_n -= got;
    pthread_mutex_unlock(&out_lock);
    return got;
}

static void out_clear(void)
{
    pthread_mutex_lock(&out_lock);
    out_r = out_w = out_n = 0;
    pthread_mutex_unlock(&out_lock);
}

static void set_input_active(uint64 sch, int active)
{
    ts3.setClientSelfVariableAsInt(sch, CLIENT_INPUT_DEACTIVATED, active ? INPUT_ACTIVE : INPUT_DEACTIVATED);
    ts3.flushClientSelfUpdates(sch, NULL);
}

static void ts_add(struct timespec* t, long ns)
{
    t->tv_nsec += ns;
    while (t->tv_nsec >= 1000000000L) {
        t->tv_nsec -= 1000000000L;
        t->tv_sec++;
    }
}

/* Duwt elke 20 ms een frame in het custom capture-device zolang er audio is,
 * en trekt de playback-kant leeg zodat de client stemmen blijft decoderen. */
static void* audio_pump(void* arg)
{
    (void)arg;
    int16_t         frame[FRAME_SAMPLES];
    int16_t         sink[FRAME_SAMPLES];
    int             talking = 0, tail = 0;
    struct timespec next;
    clock_gettime(CLOCK_MONOTONIC, &next);

    while (atomic_load(&running)) {
        ts_add(&next, 20 * 1000000L);
        clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &next, NULL);

        uint64 sch = atomic_load(&active_sch);
        if (!sch || !atomic_load(&devices_open))
            continue;

        ts3.acquireCustomPlaybackData(DEVICE_ID, sink, FRAME_SAMPLES);

        size_t got = out_read(frame, FRAME_SAMPLES);
        if (got) {
            if (got < FRAME_SAMPLES)
                memset(frame + got, 0, (FRAME_SAMPLES - got) * sizeof(int16_t));
            if (!talking) {
                set_input_active(sch, 1);
                talking = 1;
                queue_push(F_EVENT, "{\"ev\":\"speaking\",\"on\":true}", 27, NULL, 0);
            }
            tail = TAIL_FRAMES;
            ts3.processCustomCaptureData(DEVICE_ID, frame, FRAME_SAMPLES);
        } else if (talking) {
            /* Korte stilte-staart zodat het laatste woord niet wordt afgekapt. */
            memset(frame, 0, sizeof frame);
            ts3.processCustomCaptureData(DEVICE_ID, frame, FRAME_SAMPLES);
            if (--tail <= 0) {
                set_input_active(sch, 0);
                talking = 0;
                queue_push(F_EVENT, "{\"ev\":\"speaking\",\"on\":false}", 28, NULL, 0);
            }
        }
    }
    return NULL;
}

/* ---------- TCP-bridge ---------- */

static int core_fd = -1;

static int read_full(int fd, void* buf, size_t n)
{
    uint8_t* p = buf;
    while (n) {
        ssize_t r = recv(fd, p, n, 0);
        if (r <= 0) {
            if (r < 0 && errno == EINTR)
                continue;
            return -1;
        }
        p += r;
        n -= (size_t)r;
    }
    return 0;
}

static int write_full(int fd, const void* buf, size_t n)
{
    const uint8_t* p = buf;
    while (n) {
        ssize_t r = send(fd, p, n, MSG_NOSIGNAL);
        if (r <= 0) {
            if (r < 0 && errno == EINTR)
                continue;
            return -1;
        }
        p += r;
        n -= (size_t)r;
    }
    return 0;
}

static void* writer_thread(void* arg)
{
    int fd = (int)(intptr_t)arg;
    while (atomic_load(&core_connected)) {
        pthread_mutex_lock(&q_lock);
        while (!q_head && atomic_load(&core_connected))
            pthread_cond_wait(&q_cond, &q_lock);
        struct frame* f = q_head;
        if (f) {
            q_head = f->next;
            if (!q_head)
                q_tail = NULL;
            q_bytes -= f->len;
        }
        pthread_mutex_unlock(&q_lock);
        if (!f)
            break;
        uint8_t hdr[5] = {f->type, (uint8_t)(f->len >> 24), (uint8_t)(f->len >> 16), (uint8_t)(f->len >> 8), (uint8_t)f->len};
        int     err    = write_full(fd, hdr, 5) || write_full(fd, f->data, f->len);
        free(f);
        if (err) {
            shutdown(fd, SHUT_RDWR);
            break;
        }
    }
    return NULL;
}

/* Splitst een commando op tabs; retourneert het aantal velden. */
static int split_fields(char* s, char** out, int max)
{
    int n = 0;
    while (n < max) {
        out[n++] = s;
        char* t  = strchr(s, '\t');
        if (!t)
            break;
        *t = 0;
        s  = t + 1;
    }
    return n;
}

static const char* make_return_code(const char* action, uint64 target);

static void handle_command(char* cmd)
{
    uint64 sch = atomic_load(&active_sch);
    char*  f[4] = {0};
    int    n    = split_fields(cmd, f, 4);
    if (!sch) {
        queue_push(F_EVENT, "{\"ev\":\"error\",\"msg\":\"not connected\"}", 37, NULL, 0);
        return;
    }
    anyID me = 0;
    ts3.getClientID(sch, &me);

    if (!strcmp(f[0], "clients")) {
        emit_clients(sch);
    } else if (!strcmp(f[0], "channels")) {
        emit_channels(sch);
    } else if (!strcmp(f[0], "ready")) {
        emit_ready(sch);
    } else if (!strcmp(f[0], "subscribe")) {
        if (n >= 2) {
            uint64 one[2] = {strtoull(f[1], NULL, 10), 0};
            ts3.requestChannelSubscribe(sch, one, make_return_code("subscribe", one[0]));
        } else {
            ts3.requestChannelSubscribeAll(sch, make_return_code("subscribe", 0));
        }
    } else if (!strcmp(f[0], "move") && n >= 2) {
        ts3.requestClientMove(sch, me, strtoull(f[1], NULL, 10), n >= 3 ? f[2] : "", NULL);
    } else if (!strcmp(f[0], "chanmsg") && n >= 2) {
        uint64 ch = 0;
        ts3.getChannelOfClient(sch, me, &ch);
        ts3.requestSendChannelTextMsg(sch, f[1], ch, NULL);
    } else if (!strcmp(f[0], "privmsg") && n >= 3) {
        ts3.requestSendPrivateTextMsg(sch, f[2], (anyID)strtoul(f[1], NULL, 10), NULL);
    } else if (!strcmp(f[0], "moveclient") && n >= 3) {
        anyID target = (anyID)strtoul(f[1], NULL, 10);
        ts3.requestClientMove(sch, target, strtoull(f[2], NULL, 10), n >= 4 ? f[3] : "", make_return_code("move", target));
    } else if (!strcmp(f[0], "editchannel") && n >= 4) {
        /* editchannel <cid> <name|description> <waarde> */
        uint64 cid  = strtoull(f[1], NULL, 10);
        size_t flag = !strcmp(f[2], "name") ? CHANNEL_NAME : CHANNEL_DESCRIPTION;
        /* Het protocol kent geen regeleinden in velden; de core stuurt ze als "\\n". */
        for (char *r = f[3], *w = f[3]; ; r++, w++) {
            if (r[0] == '\\' && r[1] == 'n') {
                *w = '\n';
                r++;
            } else {
                *w = *r;
            }
            if (!*r)
                break;
        }
        ts3.setChannelVariableAsString(sch, cid, flag, f[3]);
        ts3.flushChannelUpdates(sch, cid, make_return_code("channel", cid));
    } else if (!strcmp(f[0], "away") && n >= 2) {
        ts3.setClientSelfVariableAsInt(sch, CLIENT_AWAY, atoi(f[1]) ? AWAY_ZZZ : AWAY_NONE);
        ts3.setClientSelfVariableAsString(sch, CLIENT_AWAY_MESSAGE, n >= 3 ? f[2] : "");
        ts3.flushClientSelfUpdates(sch, NULL);
    } else if (!strcmp(f[0], "poke") && n >= 3) {
        ts3.requestClientPoke(sch, (anyID)strtoul(f[1], NULL, 10), f[2], NULL);
    } else if (!strcmp(f[0], "nick") && n >= 2) {
        ts3.setClientSelfVariableAsString(sch, CLIENT_NICKNAME, f[1]);
        ts3.flushClientSelfUpdates(sch, NULL);
    } else {
        struct sbuf s = {0};
        sb_printf(&s, "{\"ev\":\"error\",\"msg\":\"unknown command\",\"cmd\":");
        sb_jstr(&s, f[0]);
        sb_put(&s, "}", 1);
        emit(&s);
    }
}

static void serve_core(int fd)
{
    uint8_t hdr[5];
    /* Eerste frame moet AUTH zijn met het juiste token. */
    if (read_full(fd, hdr, 5) || hdr[0] != F_AUTH)
        return;
    uint32_t len = ((uint32_t)hdr[1] << 24) | ((uint32_t)hdr[2] << 16) | ((uint32_t)hdr[3] << 8) | hdr[4];
    if (len == 0 || len >= sizeof bridge_token)
        return;
    char tok[sizeof bridge_token];
    if (read_full(fd, tok, len))
        return;
    tok[len]          = 0;
    size_t   tlen     = strlen(bridge_token);
    unsigned mismatch = (unsigned)(len ^ tlen);
    for (size_t i = 0; i < len; i++)
        mismatch |= (unsigned char)tok[i] ^ (unsigned char)bridge_token[i % tlen];
    if (mismatch) {
        logf_(LogLevel_WARNING, "core gave a wrong token, connection closed");
        return;
    }

    queue_clear();
    atomic_store(&core_connected, 1);
    pthread_t wt;
    pthread_create(&wt, NULL, writer_thread, (void*)(intptr_t)fd);
    logf_(LogLevel_INFO, "core connected");

    uint64 sch = atomic_load(&active_sch);
    if (sch)
        emit_ready(sch);

    uint8_t* buf = NULL;
    size_t   cap = 0;
    for (;;) {
        if (read_full(fd, hdr, 5))
            break;
        len = ((uint32_t)hdr[1] << 24) | ((uint32_t)hdr[2] << 16) | ((uint32_t)hdr[3] << 8) | hdr[4];
        if (len > 16 * 1024 * 1024)
            break;
        if (len + 1 > cap) {
            uint8_t* nb = realloc(buf, len + 1);
            if (!nb)
                break;
            buf = nb;
            cap = len + 1;
        }
        if (len && read_full(fd, buf, len))
            break;
        buf[len] = 0;
        switch (hdr[0]) {
        case F_COMMAND:
            handle_command((char*)buf);
            break;
        case F_AUDIO_OUT:
            out_write((const int16_t*)buf, len / 2);
            break;
        case F_AUDIO_CLEAR:
            out_clear();
            break;
        default:
            break;
        }
    }
    free(buf);

    atomic_store(&core_connected, 0);
    pthread_mutex_lock(&q_lock);
    pthread_cond_broadcast(&q_cond);
    pthread_mutex_unlock(&q_lock);
    pthread_join(wt, NULL);
    queue_clear();
    out_clear();
    logf_(LogLevel_INFO, "core disconnected");
}

static void* accept_thread(void* arg)
{
    int ls = (int)(intptr_t)arg;
    while (atomic_load(&running)) {
        int fd = accept(ls, NULL, NULL);
        if (fd < 0) {
            if (errno == EINTR)
                continue;
            if (!atomic_load(&running))
                break;
            usleep(200000);
            continue;
        }
        int one = 1;
        setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof one);
        core_fd = fd;
        serve_core(fd);
        core_fd = -1;
        close(fd);
    }
    return NULL;
}

static int listen_sock = -1;
static pthread_t accept_tid, pump_tid;

EXPORT void ts3plugin_onConnectStatusChangeEvent(uint64 sch, int newStatus, unsigned int errorNumber);

/* ---------- verbinding ---------- */

static atomic_long disconnected_since; /* epoch s; 0 = verbonden */
static int        reconnect_timeout = 60;

static const char* env_or(const char* name, const char* fallback)
{
    const char* v = getenv(name);
    return (v && *v) ? v : fallback;
}

/* De officiële client verbindt niet vanzelf opnieuw na een kick of serverherstart.
 * In plaats van GUI-calls vanuit een eigen thread (niet thread-safe) stoppen we het
 * proces; de container-restartpolicy start een verse client. */
static void* watchdog_thread(void* arg)
{
    (void)arg;
    while (atomic_load(&running)) {
        sleep(5);
        long since = atomic_load(&disconnected_since);
        if (since && time(NULL) - since > reconnect_timeout) {
            logf_(LogLevel_ERROR, "no connection for %d s, exiting so the container restarts", reconnect_timeout);
            _exit(1);
        }
    }
    return NULL;
}

/* ---------- netjes afsluiten ---------- */

/* Bij een harde kill blijft de sessie op de server hangen tot de time-out, en weigert de
 * server een nieuwe verbinding met dezelfde identiteit ("maximum number of connections").
 * Daarom bij SIGTERM/SIGINT eerst netjes uitloggen. sem_post is async-signal-safe. */
static sem_t shutdown_sem;

static void on_signal(int sig)
{
    (void)sig;
    sem_post(&shutdown_sem);
}

static void* shutdown_thread(void* arg)
{
    (void)arg;
    while (sem_wait(&shutdown_sem) != 0 && errno == EINTR) {
    }
    uint64 sch = atomic_load(&active_sch);
    if (sch) {
        ts3.stopConnection(sch, "dj-bot stopt");
        usleep(500 * 1000);
    }
    fprintf(stderr, "[djbot-bridge] stopped\n");
    _exit(0);
    return NULL;
}

static void install_shutdown_handler(void)
{
    sem_init(&shutdown_sem, 0, 0);
    pthread_t t;
    pthread_create(&t, NULL, shutdown_thread, NULL);
    pthread_detach(t);
    struct sigaction sa = {0};
    sa.sa_handler = on_signal;
    sigemptyset(&sa.sa_mask);
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGINT, &sa, NULL);
}

/* ---------- verplichte plugin-exports ---------- */

EXPORT const char* ts3plugin_name(void) { return "dj-bot bridge"; }
EXPORT const char* ts3plugin_version(void) { return "0.1.0"; }
EXPORT int         ts3plugin_apiVersion(void) { return PLUGIN_API_VERSION; }
EXPORT const char* ts3plugin_author(void) { return "Mairel Solutions"; }
EXPORT const char* ts3plugin_description(void) { return "Audio/event bridge for dj-bot"; }
EXPORT void        ts3plugin_setFunctionPointers(const struct TS3Functions funcs) { ts3 = funcs; }
EXPORT void        ts3plugin_freeMemory(void* data) { free(data); }

/* Return codes moeten via createReturnCode met onze plugin-ID gemaakt worden; alleen dan stuurt de
 * client serverfouten op die verzoeken naar deze plugin. We onthouden welke code bij welke client hoort. */
static char plugin_id[128];
#define RC_SLOTS 32
static struct {
    char   code[64];
    char   action[16];
    uint64 target;
} rc_slots[RC_SLOTS];
static int             rc_next;
static pthread_mutex_t rc_lock = PTHREAD_MUTEX_INITIALIZER;

EXPORT void ts3plugin_registerPluginID(const char* id)
{
    snprintf(plugin_id, sizeof plugin_id, "%s", id ? id : "");
}

static const char* make_return_code(const char* action, uint64 target)
{
    pthread_mutex_lock(&rc_lock);
    int slot = rc_next++ % RC_SLOTS;
    rc_slots[slot].code[0] = 0;
    if (plugin_id[0])
        ts3.createReturnCode(plugin_id, rc_slots[slot].code, sizeof rc_slots[slot].code);
    snprintf(rc_slots[slot].action, sizeof rc_slots[slot].action, "%s", action);
    rc_slots[slot].target = target;
    pthread_mutex_unlock(&rc_lock);
    return rc_slots[slot].code[0] ? rc_slots[slot].code : NULL;
}

static int lookup_return_code(const char* code, char* action, size_t action_len, uint64* target)
{
    if (!code || !code[0])
        return 0;
    pthread_mutex_lock(&rc_lock);
    int found = 0;
    for (int i = 0; i < RC_SLOTS; i++) {
        if (rc_slots[i].code[0] && !strcmp(rc_slots[i].code, code)) {
            snprintf(action, action_len, "%s", rc_slots[i].action);
            *target = rc_slots[i].target;
            found = 1;
            break;
        }
    }
    pthread_mutex_unlock(&rc_lock);
    return found;
}
EXPORT int         ts3plugin_requestAutoload(void) { return 1; }

EXPORT int ts3plugin_init(void)
{
    const char* port = getenv("DJBOT_BRIDGE_PORT");
    const char* tok  = getenv("DJBOT_BRIDGE_TOKEN");
    if (port && *port)
        bridge_port = atoi(port);
    if (!tok || strlen(tok) < 16 || strlen(tok) >= sizeof bridge_token) {
        /* Fail-safe: zonder (voldoende lang) token geen bridge. */
        logf_(LogLevel_ERROR, "DJBOT_BRIDGE_TOKEN missing or too short (min 16), bridge disabled");
        return 0;
    }
    strcpy(bridge_token, tok);

    out_buf = calloc(OUT_CAPACITY, sizeof(int16_t));
    if (!out_buf)
        return 1;

    unsigned int err = ts3.registerCustomDevice(DEVICE_ID, "dj-bot", SAMPLE_RATE, 1, SAMPLE_RATE, 1);
    if (err != ERROR_ok)
        logf_(LogLevel_ERROR, "registerCustomDevice failed: %u", err);

    listen_sock = socket(AF_INET, SOCK_STREAM, 0);
    int one     = 1;
    setsockopt(listen_sock, SOL_SOCKET, SO_REUSEADDR, &one, sizeof one);
    struct sockaddr_in addr = {.sin_family = AF_INET, .sin_port = htons((uint16_t)bridge_port), .sin_addr.s_addr = htonl(INADDR_ANY)};
    if (bind(listen_sock, (struct sockaddr*)&addr, sizeof addr) || listen(listen_sock, 1)) {
        logf_(LogLevel_ERROR, "bridge cannot listen on port %d: %s", bridge_port, strerror(errno));
        close(listen_sock);
        listen_sock = -1;
        return 0;
    }

    reconnect_timeout = atoi(env_or("TS_RECONNECT_TIMEOUT", "60"));
    if (reconnect_timeout < 10)
        reconnect_timeout = 10;

    atomic_store(&running, 1);
    pthread_t wd;
    pthread_create(&accept_tid, NULL, accept_thread, (void*)(intptr_t)listen_sock);
    pthread_create(&pump_tid, NULL, audio_pump, NULL);
    pthread_create(&wd, NULL, watchdog_thread, NULL);
    pthread_detach(wd);
    install_shutdown_handler();
    /* De client verbindt zelf via de ts3server://-URL uit de entrypoint. */
    atomic_store(&disconnected_since, (long)time(NULL));
    logf_(LogLevel_INFO, "bridge listening on port %d", bridge_port);

    /* Bij het (her)laden kan er al een verbinding zijn. */
    uint64* handlers = NULL;
    if (ts3.getServerConnectionHandlerList(&handlers) == ERROR_ok) {
        for (int i = 0; handlers[i]; i++) {
            int st = 0;
            ts3.getConnectionStatus(handlers[i], &st);
            if (st == STATUS_CONNECTION_ESTABLISHED)
                ts3plugin_onConnectStatusChangeEvent(handlers[i], STATUS_CONNECTION_ESTABLISHED, ERROR_ok);
        }
        ts3.freeMemory(handlers);
    }
    return 0;
}

EXPORT void ts3plugin_shutdown(void)
{
    atomic_store(&running, 0);
    if (listen_sock >= 0) {
        shutdown(listen_sock, SHUT_RDWR);
        close(listen_sock);
        pthread_join(accept_tid, NULL);
        pthread_join(pump_tid, NULL);
    }
    if (core_fd >= 0)
        shutdown(core_fd, SHUT_RDWR);
    ts3.unregisterCustomDevice(DEVICE_ID);
    free(out_buf);
    out_buf = NULL;
}

/* ---------- TeamSpeak-events ---------- */

/* Het profiel in settings.db opent normaal al ons custom device; alleen als de
 * client iets anders koos, sluiten en opnieuw openen. */
static unsigned int ensure_device(uint64 sch, int capture)
{
    char*        mode = NULL;
    char*        name = NULL;
    int          dflt = 0;
    unsigned int e1   = capture ? ts3.getCurrentCaptureMode(sch, &mode) : ts3.getCurrentPlayBackMode(sch, &mode);
    unsigned int e2   = capture ? ts3.getCurrentCaptureDeviceName(sch, &name, &dflt) : ts3.getCurrentPlaybackDeviceName(sch, &name, &dflt);
    int          ok   = e1 == ERROR_ok && e2 == ERROR_ok && mode && name && !strcmp(mode, "custom") && !strcmp(name, DEVICE_ID);
    logf_(LogLevel_INFO, "%s device: mode=%s device=%s", capture ? "capture" : "playback", mode ? mode : "-", name ? name : "-");
    if (mode)
        ts3.freeMemory(mode);
    if (name)
        ts3.freeMemory(name);
    if (ok)
        return ERROR_ok;
    if (capture) {
        ts3.closeCaptureDevice(sch);
        return ts3.openCaptureDevice(sch, "custom", DEVICE_ID);
    }
    ts3.closePlaybackDevice(sch);
    return ts3.openPlaybackDevice(sch, "custom", DEVICE_ID);
}

static void open_devices(uint64 sch)
{
    unsigned int e1 = ensure_device(sch, 1);
    unsigned int e2 = ensure_device(sch, 0);
    ts3.setPreProcessorConfigValue(sch, "vad", "false");
    ts3.setPreProcessorConfigValue(sch, "agc", "false");
    ts3.setPreProcessorConfigValue(sch, "denoise", "false");
    ts3.setPreProcessorConfigValue(sch, "echo_canceling", "false");
    set_input_active(sch, 0);
    logf_(LogLevel_INFO, "custom devices opened (capture=%u playback=%u)", e1, e2);
    atomic_store(&devices_open, e1 == ERROR_ok && e2 == ERROR_ok);
}

EXPORT void ts3plugin_onConnectStatusChangeEvent(uint64 sch, int newStatus, unsigned int errorNumber)
{
    struct sbuf s = {0};
    sb_printf(&s, "{\"ev\":\"status\",\"status\":%d,\"error\":%u}", newStatus, errorNumber);
    emit(&s);

    if (newStatus == STATUS_CONNECTION_ESTABLISHED) {
        if (!out_buf)
            return;
        atomic_store(&active_sch, sch);
        atomic_store(&disconnected_since, 0);
        open_devices(sch);
        emit_ready(sch);
        /* Zonder abonnement ziet de client alleen zijn eigen kanaal: geen away-status, joins of
         * verhuizingen van mensen elders (AFK-verhuizer, welkom, volgen). */
        ts3.requestChannelSubscribeAll(sch, make_return_code("subscribe", 0));
    } else if (newStatus == STATUS_DISCONNECTED && atomic_load(&active_sch) == sch) {
        atomic_store(&devices_open, 0);
        atomic_store(&active_sch, 0);
        atomic_store(&disconnected_since, (long)time(NULL));
        out_clear();
    }
}

EXPORT void ts3plugin_onClientMoveEvent(uint64 sch, anyID clid, uint64 oldCh, uint64 newCh, int visibility, const char* msg)
{
    (void)visibility;
    (void)msg;
    struct sbuf s = {0};
    sb_printf(&s, "{\"ev\":\"move\",\"from\":%llu,\"to\":%llu,\"client\":", (unsigned long long)oldCh, (unsigned long long)newCh);
    sb_client(&s, sch, clid);
    sb_put(&s, "}", 1);
    emit(&s);
}

EXPORT void ts3plugin_onClientMoveTimeoutEvent(uint64 sch, anyID clid, uint64 oldCh, uint64 newCh, int visibility, const char* msg)
{
    ts3plugin_onClientMoveEvent(sch, clid, oldCh, newCh, visibility, msg);
}

/* Verplaatst, gekickt of geband door iemand anders (of door Johan zelf) komt niet via
 * onClientMoveEvent binnen; zonder deze callbacks klopt het kanaal in de core niet meer. */
EXPORT void ts3plugin_onClientMoveMovedEvent(uint64 sch, anyID clid, uint64 oldCh, uint64 newCh, int visibility, anyID moverID,
                                             const char* moverName, const char* moverUid, const char* msg)
{
    (void)moverID;
    (void)moverName;
    (void)moverUid;
    ts3plugin_onClientMoveEvent(sch, clid, oldCh, newCh, visibility, msg);
}

EXPORT void ts3plugin_onClientKickFromChannelEvent(uint64 sch, anyID clid, uint64 oldCh, uint64 newCh, int visibility, anyID kickerID,
                                                   const char* kickerName, const char* kickerUid, const char* msg)
{
    (void)kickerID;
    (void)kickerName;
    (void)kickerUid;
    ts3plugin_onClientMoveEvent(sch, clid, oldCh, newCh, visibility, msg);
}

EXPORT void ts3plugin_onClientKickFromServerEvent(uint64 sch, anyID clid, uint64 oldCh, uint64 newCh, int visibility, anyID kickerID,
                                                  const char* kickerName, const char* kickerUid, const char* msg)
{
    (void)kickerID;
    (void)kickerName;
    (void)kickerUid;
    ts3plugin_onClientMoveEvent(sch, clid, oldCh, newCh, visibility, msg);
}

EXPORT void ts3plugin_onClientBanFromServerEvent(uint64 sch, anyID clid, uint64 oldCh, uint64 newCh, int visibility, anyID kickerID,
                                                 const char* kickerName, const char* kickerUid, uint64 time, const char* msg)
{
    (void)kickerID;
    (void)kickerName;
    (void)kickerUid;
    (void)time;
    ts3plugin_onClientMoveEvent(sch, clid, oldCh, newCh, visibility, msg);
}

/* Iemand komt in of uit beeld doordat Johan van kanaal wisselt of (de)abonneert: geen join of
 * vertrek, alleen zichtbaarheid. Zonder dit kent de core de mensen in zijn nieuwe kanaal niet. */
EXPORT void ts3plugin_onClientMoveSubscriptionEvent(uint64 sch, anyID clid, uint64 oldCh, uint64 newCh, int visibility)
{
    (void)visibility;
    struct sbuf s = {0};
    sb_printf(&s, "{\"ev\":\"visible\",\"from\":%llu,\"to\":%llu,\"client\":", (unsigned long long)oldCh,
              (unsigned long long)newCh);
    sb_client(&s, sch, clid);
    sb_put(&s, "}", 1);
    emit(&s);
}

/* Abonnement klaar: de volledige lijst opnieuw sturen, zonder join-events (geen welkomstspam). */
EXPORT void ts3plugin_onChannelSubscribeFinishedEvent(uint64 sch)
{
    emit_clients(sch);
}

EXPORT void ts3plugin_onNewChannelCreatedEvent(uint64 sch, uint64 channelID, uint64 channelParentID, anyID invokerID,
                                               const char* invokerName, const char* invokerUid)
{
    (void)channelID;
    (void)channelParentID;
    (void)invokerID;
    (void)invokerName;
    (void)invokerUid;
    ts3.requestChannelSubscribeAll(sch, make_return_code("subscribe", 0));
}

EXPORT int ts3plugin_onTextMessageEvent(uint64 sch, anyID targetMode, anyID toID, anyID fromID, const char* fromName, const char* fromUid, const char* message, int ffIgnored)
{
    (void)sch;
    (void)toID;
    if (ffIgnored)
        return 0;
    struct sbuf s = {0};
    sb_printf(&s, "{\"ev\":\"text\",\"mode\":%u,\"from\":%u,\"from_uid\":", (unsigned)targetMode, (unsigned)fromID);
    sb_jstr(&s, fromUid);
    sb_put(&s, ",\"from_nick\":", 13);
    sb_jstr(&s, fromName);
    sb_put(&s, ",\"msg\":", 7);
    sb_jstr(&s, message);
    sb_put(&s, "}", 1);
    emit(&s);
    return 0;
}

EXPORT void ts3plugin_onTalkStatusChangeEvent(uint64 sch, int status, int isReceivedWhisper, anyID clid)
{
    (void)sch;
    struct sbuf s = {0};
    sb_printf(&s, "{\"ev\":\"talk\",\"clid\":%u,\"talking\":%d,\"whisper\":%d}", (unsigned)clid, status, isReceivedWhisper);
    emit(&s);
}

EXPORT void ts3plugin_onEditPlaybackVoiceDataEvent(uint64 sch, anyID clid, short* samples, int sampleCount, int channels)
{
    (void)sch;
    if (!atomic_load(&core_connected) || sampleCount <= 0 || channels <= 0)
        return;
    int16_t  mono[4096];
    uint16_t id = (uint16_t)clid;
    uint8_t  hdr[2] = {(uint8_t)(id & 0xff), (uint8_t)(id >> 8)};
    int      n      = sampleCount < 4096 ? sampleCount : 4096;
    for (int i = 0; i < n; i++) {
        int acc = 0;
        for (int c = 0; c < channels; c++)
            acc += samples[i * channels + c];
        mono[i] = (int16_t)(acc / channels);
    }
    queue_push(F_VOICE, hdr, 2, mono, (uint32_t)n * 2);
}

EXPORT void ts3plugin_onUpdateClientEvent(uint64 sch, anyID clid, anyID invokerID, const char* invokerName, const char* invokerUid)
{
    (void)invokerID;
    (void)invokerName;
    (void)invokerUid;
    struct sbuf s = {0};
    sb_printf(&s, "{\"ev\":\"update\",\"client\":");
    sb_client(&s, sch, clid);
    sb_put(&s, "}", 1);
    emit(&s);
}

EXPORT int ts3plugin_onServerErrorEvent(uint64 sch, const char* errorMessage, unsigned int error, const char* returnCode, const char* extraMessage)
{
    (void)sch;
    char   action[16];
    uint64 target = 0;
    if (!lookup_return_code(returnCode, action, sizeof action, &target))
        return 0;
    if (error != ERROR_ok) {
        struct sbuf s = {0};
        sb_printf(&s, "{\"ev\":\"server_error\",\"action\":\"%s\",\"target\":%llu,\"error\":%u,\"msg\":", action,
                  (unsigned long long)target, error);
        sb_jstr(&s, errorMessage);
        sb_put(&s, ",\"extra\":", 9);
        sb_jstr(&s, extraMessage);
        sb_put(&s, "}", 1);
        emit(&s);
    }
    return 1; /* eigen verzoek: geen foutdialoog in de (onzichtbare) client */
}

/* Rechtenfouten (bijv. geen i_client_move_power) komen via deze callback, niet via onServerErrorEvent. */
EXPORT int ts3plugin_onServerPermissionErrorEvent(uint64 sch, const char* errorMessage, unsigned int error, const char* returnCode, unsigned int failedPermissionID)
{
    (void)sch;
    char   action[16];
    uint64 target = 0;
    if (!lookup_return_code(returnCode, action, sizeof action, &target))
        return 0;
    struct sbuf s = {0};
    sb_printf(&s, "{\"ev\":\"server_error\",\"action\":\"%s\",\"target\":%llu,\"error\":%u,\"permission_id\":%u,\"msg\":",
              action, (unsigned long long)target, error, failedPermissionID);
    sb_jstr(&s, errorMessage);
    sb_put(&s, "}", 1);
    emit(&s);
    return 1;
}
