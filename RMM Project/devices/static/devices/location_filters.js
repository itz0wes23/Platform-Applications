for (const filter of document.querySelectorAll("[data-location-filter] select")) {
  filter.addEventListener("change", () => filter.form.requestSubmit());
}
