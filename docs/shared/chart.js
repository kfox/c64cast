// Tooltips and filters for the charts build_site.py inlines: an
// `svg[data-chart]` whose marks are `g.run` elements, each carrying its
// tooltip in `data-tip` and its facets in `data-platform` and `data-audio`
// (drawn by scripts/frame_rates.py). The PDF prints the same SVG without this.

(() => {
  const FACETS = [
    { key: "platform", all: "All platforms", label: (run) => run.dataset.platform },
    { key: "audio", all: "All audio", label: (run) => run.dataset.audioLabel },
  ];

  function enhance(svg) {
    const figure = svg.closest("figure");
    const runs = [...svg.querySelectorAll("g.run")];
    if (!figure || runs.length === 0) return;

    const chosen = {};
    const controls = document.createElement("div");
    controls.className = "chart-filters";
    for (const facet of FACETS) {
      const values = new Map();
      for (const run of runs) values.set(run.dataset[facet.key], facet.label(run));
      const group = document.createElement("div");
      group.className = "chart-filter";
      group.setAttribute("role", "group");
      group.setAttribute("aria-label", facet.all);
      for (const [value, label] of [[null, facet.all], ...values]) {
        const chip = document.createElement("button");
        chip.type = "button";
        chip.textContent = label;
        chip.setAttribute("aria-pressed", String(value === null));
        chip.addEventListener("click", () => {
          chosen[facet.key] = value;
          for (const other of group.children) {
            other.setAttribute("aria-pressed", String(other === chip));
          }
          apply();
        });
        group.append(chip);
      }
      controls.append(group);
    }
    figure.prepend(controls);

    function apply() {
      for (const run of runs) {
        const shown = FACETS.every(
          (f) => chosen[f.key] == null || run.dataset[f.key] === chosen[f.key],
        );
        run.classList.toggle("dimmed", !shown);
      }
    }

    const tip = document.createElement("div");
    tip.className = "chart-tip";
    tip.hidden = true;
    figure.append(tip);

    function show(run, x, y) {
      tip.textContent = run.dataset.tip;
      tip.hidden = false;
      const box = figure.getBoundingClientRect();
      const left = Math.min(x - box.left + 12, box.width - tip.offsetWidth);
      tip.style.left = `${Math.max(0, left)}px`;
      tip.style.top = `${y - box.top + 16}px`;
    }

    for (const run of runs) {
      // The tooltip replaces the browser's own, which would show it twice.
      run.querySelector("title")?.remove();
      run.setAttribute("tabindex", "0");
      run.setAttribute("aria-label", run.dataset.tip);
      run.addEventListener("pointermove", (e) => show(run, e.clientX, e.clientY));
      run.addEventListener("pointerleave", () => (tip.hidden = true));
      run.addEventListener("focus", () => {
        const r = run.getBoundingClientRect();
        show(run, r.left + r.width / 3, r.top + r.height / 2);
      });
      run.addEventListener("blur", () => (tip.hidden = true));
    }
  }

  document.querySelectorAll("svg[data-chart]").forEach(enhance);
})();
