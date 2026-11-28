const installForm = document.querySelector("#patch-install-form");
const selectionCount = document.querySelector("#patch-selection-count");
const installButton = installForm.querySelector("button");

function updateSelection() {
  const count = new FormData(installForm).getAll("update").length;
  selectionCount.textContent = count > 20 ? "Select up to 20" : `${count} selected`;
  installButton.disabled = count === 0 || count > 20;
}

for (const control of installForm.elements) {
  if (control.type === "checkbox") control.addEventListener("change", updateSelection);
}
updateSelection();
