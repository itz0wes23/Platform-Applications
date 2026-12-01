const shell = document.querySelector("[data-shell]");
const toggle = shell.querySelector(".sidebar-toggle");
const sidebar = shell.querySelector(".sidebar");
const preferenceKey = "rmm-sidebar-collapsed";

function setSidebarVisibility(collapsed) {
  sidebar.hidden = collapsed;
  shell.classList.toggle("sidebar-collapsed", collapsed);
  toggle.setAttribute("aria-expanded", String(!collapsed));
  toggle.title = collapsed ? "Show navigation" : "Hide navigation";
  toggle.setAttribute("aria-label", toggle.title);
}

const narrowLayout = window.matchMedia("(max-width: 850px)").matches;
try {
  const preference = localStorage.getItem(preferenceKey);
  setSidebarVisibility(preference === null ? narrowLayout : preference === "true");
} catch {
  setSidebarVisibility(narrowLayout);
}
toggle.hidden = false;
toggle.addEventListener("click", () => {
  setSidebarVisibility(!sidebar.hidden);
  try {
    localStorage.setItem(preferenceKey, String(sidebar.hidden));
  } catch {
    // Browser storage is optional.
  }
});
