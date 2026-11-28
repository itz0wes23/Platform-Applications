const copyButton = document.querySelector("#copy-token");
const token = document.querySelector("#enrollment-token");
const status = document.querySelector("#copy-status");

copyButton.hidden = false;
copyButton.addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText(token.value);
    status.textContent = "Token copied.";
  } catch {
    token.select();
    status.textContent = "Press Ctrl+C to copy the selected token.";
  }
});
