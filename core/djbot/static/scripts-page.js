(() => {
  const card = document.getElementById("scripts-card");
  if (!card || card.dataset.wired) return;
  card.dataset.wired = "1";
  const groups = document.getElementById("script-groups");
  const form = document.getElementById("order-form");
  const status = document.getElementById("order-status");
  const lockButton = card.querySelector('[data-action="lock"]');
  const OPEN_KEY = "djbot.scripts.open.";
  let saveTimer = null;

  // Uitklapstand per blok onthouden, ook na het aan/uit-zetten (dan wordt de lijst opnieuw opgebouwd).
  function restoreOpen() {
    groups.querySelectorAll("details[data-group]").forEach((d) => {
      const stored = localStorage.getItem(OPEN_KEY + d.dataset.group);
      if (stored !== null) d.open = stored === "1";
    });
  }
  groups.addEventListener("toggle", (e) => {
    const d = e.target;
    if (d.matches && d.matches("details[data-group]")) localStorage.setItem(OPEN_KEY + d.dataset.group, d.open ? "1" : "0");
  }, true);
  restoreOpen();

  function setLocked(locked) {
    card.classList.toggle("locked", locked);
    lockButton.setAttribute("aria-pressed", locked ? "false" : "true");
    lockButton.querySelector("use").setAttribute("href", locked ? "#i-lock" : "#i-unlock");
    lockButton.querySelector("span").textContent = locked ? "Volgorde aanpassen" : "Volgorde vastzetten";
  }
  lockButton.addEventListener("click", () => setLocked(!card.classList.contains("locked")));

  function save() {
    clearTimeout(saveTimer);
    saveTimer = setTimeout(() => {
      form.replaceChildren(...[...groups.querySelectorAll("tr[data-id]")].map((tr) => {
        const input = document.createElement("input");
        input.type = "hidden";
        input.name = "order";
        input.value = tr.dataset.id;
        return input;
      }));
      form.requestSubmit();
    }, 300);
  }

  function announce(row) {
    const rows = [...row.parentNode.children];
    status.textContent = `${row.dataset.name}: plaats ${rows.indexOf(row) + 1} van ${rows.length}`;
  }

  // Slepen met pointer-events: werkt met muis én touch (HTML5 drag-and-drop niet op telefoons).
  let drag = null;
  groups.addEventListener("pointerdown", (e) => {
    const grip = e.target.closest(".grip");
    if (!grip || card.classList.contains("locked") || e.button !== 0) return;
    e.preventDefault();
    const row = grip.closest("tr");
    drag = { grip, row, start: [...row.parentNode.children].indexOf(row), id: e.pointerId, y: e.clientY };
    grip.setPointerCapture(e.pointerId);
    row.classList.add("dragging");
    drag.frame = requestAnimationFrame(autoScroll);
  });
  function placeAt(y) {
    const body = drag.row.parentNode;
    const after = [...body.children].find((tr) => {
      if (tr === drag.row) return false;
      const r = tr.getBoundingClientRect();
      return y < r.top + r.height / 2;
    });
    if (after) {
      if (after !== drag.row.nextElementSibling) body.insertBefore(drag.row, after);
    } else if (body.lastElementChild !== drag.row) {
      body.appendChild(drag.row);
    }
  }
  // Bij de rand van het scherm meescrollen, zodat je ook naar een plek buiten beeld kunt slepen.
  function autoScroll() {
    if (!drag) return;
    const edge = 60;
    const step = drag.y < edge ? -12 : drag.y > window.innerHeight - edge ? 12 : 0;
    if (step) {
      window.scrollBy(0, step);
      placeAt(drag.y);
    }
    drag.frame = requestAnimationFrame(autoScroll);
  }
  groups.addEventListener("pointermove", (e) => {
    if (!drag || e.pointerId !== drag.id) return;
    drag.y = e.clientY;
    placeAt(e.clientY);
  });
  function endDrag(e) {
    if (!drag || e.pointerId !== drag.id) return;
    const { row, start } = drag;
    cancelAnimationFrame(drag.frame);
    row.classList.remove("dragging");
    drag = null;
    if ([...row.parentNode.children].indexOf(row) !== start) {
      announce(row);
      save();
    }
  }
  groups.addEventListener("pointerup", endDrag);
  groups.addEventListener("pointercancel", endDrag);

  groups.addEventListener("keydown", (e) => {
    const grip = e.target.closest(".grip");
    if (!grip || card.classList.contains("locked") || (e.key !== "ArrowUp" && e.key !== "ArrowDown")) return;
    e.preventDefault();
    const row = grip.closest("tr");
    const other = e.key === "ArrowUp" ? row.previousElementSibling : row.nextElementSibling;
    if (!other) return;
    row.parentNode.insertBefore(row, e.key === "ArrowUp" ? other : other.nextElementSibling);
    grip.focus();
    announce(row);
    save();
  });

  // Na aan/uit-zetten springt het script naar het andere blok: dat blok openen en de focus meenemen.
  let lastToggled = null;
  document.body.addEventListener("htmx:beforeRequest", (e) => {
    const tr = e.target.closest && e.target.closest("tr[data-id]");
    lastToggled = e.target.classList && e.target.classList.contains("toggle") && tr ? tr.dataset.id : null;
  });
  document.body.addEventListener("htmx:afterSwap", (e) => {
    if (e.target !== groups) return;
    restoreOpen();
    if (!lastToggled) return;
    const row = groups.querySelector(`tr[data-id="${CSS.escape(lastToggled)}"]`);
    if (row) {
      row.closest("details").open = true;
      row.querySelector(".toggle").focus();
      status.textContent = `${row.dataset.name} staat ${row.closest("details").dataset.group === "on" ? "aan" : "uit"}`;
    }
    lastToggled = null;
  });
})();
