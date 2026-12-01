const tabs = Array.from(document.querySelectorAll("[data-patch-tab]"));
const panels = Array.from(document.querySelectorAll("[data-patch-panel]"));

function showPanel(id) {
  for (const link of tabs) {
    if (link.hash === id) link.setAttribute("aria-current", "true");
    else link.removeAttribute("aria-current");
  }
  for (const panel of panels) panel.hidden = "#" + panel.id !== id;
}

const errorPanel = panels.find((panel) => panel.querySelector(".errorlist"));
const requested = tabs.some((link) => link.hash === window.location.hash) ? window.location.hash : "#profile-general";
showPanel(errorPanel ? "#" + errorPanel.id : requested);
for (const link of tabs) {
  link.addEventListener("click", (event) => {
    event.preventDefault();
    history.replaceState(null, "", link.hash);
    showPanel(link.hash);
  });
}
panels[0]?.closest("form").addEventListener("invalid", (event) => {
  const panel = event.target.closest("[data-patch-panel]");
  if (panel?.hidden) showPanel("#" + panel.id);
}, true);

const target = document.querySelector("[data-assignment-target]");
const qualifier = document.querySelector("[data-assignment-class]");
if (target && qualifier) {
  const updateQualifier = () => {
    qualifier.disabled = target.value.startsWith("device:");
  };
  target.addEventListener("change", updateQualifier);
  updateQualifier();
}

const windowForm = document.querySelector("[data-window-form]");
if (windowForm) {
  const updateFields = () => {
    const kind = windowForm.elements.kind.value;
    const repeat = windowForm.elements.repeat;
    const interval = repeat.querySelector('option[value="interval"]');
    interval.disabled = kind !== "scan";
    if (interval.disabled && repeat.value === "interval") repeat.value = "weekly";
    const visible = {
      clock: repeat.value !== "interval", hours: repeat.value === "interval", days: repeat.value === "weekly",
      day: repeat.value === "month_day", weekday: repeat.value === "month_weekday",
      ordinal: repeat.value === "month_weekday", duration: kind === "install",
    };
    for (const [name, show] of Object.entries(visible)) {
      const field = windowForm.querySelector(`[data-window-field="${name}"]`);
      field.hidden = !show && !field.querySelector(".errorlist");
    }
  };
  windowForm.elements.kind.addEventListener("change", updateFields);
  windowForm.elements.repeat.addEventListener("change", updateFields);
  updateFields();
}
