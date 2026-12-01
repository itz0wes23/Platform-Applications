const organisation = document.querySelector("[data-organisation]");
const trigger = organisation.querySelector("summary");
const search = organisation.querySelector("input[type=search]");
const empty = organisation.querySelector("[data-no-results]");
const groups = [...organisation.querySelectorAll("[data-customer]")].map(group => {
  const expand = group.querySelector(".organisation-expand");
  const sites = group.querySelector(".organisation-sites");
  const choices = [...sites.querySelectorAll("[data-site]")];
  let expanded = expand.getAttribute("aria-expanded") === "true";
  expand.hidden = false;

  function update(query) {
    const customerMatches = group.dataset.customer.toLocaleLowerCase().includes(query);
    for (const choice of choices) {
      choice.hidden = !customerMatches && !choice.dataset.site.toLocaleLowerCase().includes(query);
    }
    group.hidden = !customerMatches && choices.every(choice => choice.hidden);
    const open = query ? expandedDuringSearch : expanded;
    sites.hidden = !open;
    expand.setAttribute("aria-expanded", String(open));
    return !group.hidden;
  }

  let expandedDuringSearch = true;
  expand.addEventListener("click", () => {
    if (search.value.trim()) {
      expandedDuringSearch = !expandedDuringSearch;
    } else {
      expanded = !expanded;
    }
    update(search.value.trim().toLocaleLowerCase());
  });

  return {
    filter(query) {
      expandedDuringSearch = true;
      return update(query);
    },
  };
});

organisation.querySelector(".organisation-search").hidden = false;

function filterOrganisation() {
  const query = search.value.trim().toLocaleLowerCase();
  const matches = groups.map(group => group.filter(query));
  empty.hidden = !query || matches.includes(true);
}

filterOrganisation();
search.addEventListener("input", filterOrganisation);

organisation.addEventListener("toggle", () => {
  if (organisation.open) {
    search.focus();
  } else {
    search.value = "";
    filterOrganisation();
  }
});

document.addEventListener("pointerdown", event => {
  if (organisation.open && !organisation.contains(event.target)) {
    organisation.open = false;
  }
});
organisation.addEventListener("focusout", event => {
  if (event.relatedTarget && !organisation.contains(event.relatedTarget)) {
    organisation.open = false;
  }
});
organisation.addEventListener("keydown", event => {
  if (!organisation.open) return;
  if (event.key === "Escape") {
    event.preventDefault();
    organisation.open = false;
    trigger.focus();
  }
  if (event.key === "ArrowDown" || event.key === "ArrowUp") {
    event.preventDefault();
    const controls = [search, ...[...organisation.querySelectorAll("button")]
      .filter(button => !button.closest("[hidden]"))];
    const step = event.key === "ArrowDown" ? 1 : -1;
    const index = controls.indexOf(document.activeElement);
    const next = index < 0 ? (step > 0 ? 0 : controls.length - 1)
      : (index + step + controls.length) % controls.length;
    controls[next].focus();
  }
});
