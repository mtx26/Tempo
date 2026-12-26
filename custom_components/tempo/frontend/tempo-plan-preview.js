// Tempo's planning preview, drawn in Lia's card (display block "tempo-plan-preview").
// The block comes from Tempo with a proposal: data.days lists each changed day with its items
// before and after the change. An item that leaves the day is struck through, one that arrives or
// moves is highlighted; the others are shown as they are.

const KEY = (item) => JSON.stringify(item); // an item changed in any way counts as replaced

// Hours in Home Assistant's time zone and language (the days come grouped in Tempo's).
function hour(value, hass) {
  const date = new Date(value);
  return Number.isNaN(date.getTime())
    ? ""
    : date.toLocaleTimeString(hass?.locale?.language, {
        hour: "2-digit",
        minute: "2-digit",
        timeZone: hass?.config?.time_zone,
      });
}

function dayTitle(value, hass) {
  const date = new Date(`${value}T12:00:00Z`);
  return Number.isNaN(date.getTime())
    ? value
    : date.toLocaleDateString(hass?.locale?.language, {
        weekday: "long",
        day: "numeric",
        month: "long",
        timeZone: "UTC",
      });
}

class TempoPlanPreview extends HTMLElement {
  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    if (first && this._block) this._render();
  }

  set block(block) {
    this._block = block;
    this._render();
  }

  _render() {
    if (!this.shadowRoot) this.attachShadow({ mode: "open" });
    const days = this._block?.data?.days || [];
    this.shadowRoot.innerHTML = `
      <style>
        :host { display: block; }
        .day + .day { margin-top: 10px; }
        h4 { margin: 0 0 4px; font-size: 0.9em; font-weight: 500; }
        h4::first-letter { text-transform: uppercase; }
        ul { list-style: none; margin: 0; padding: 0; }
        li { display: flex; gap: 8px; padding: 3px 6px; border-radius: 6px; }
        li .time { flex: none; min-width: 6.5em; font-variant-numeric: tabular-nums; }
        li span { min-width: 0; overflow-wrap: anywhere; }
        .place { color: var(--secondary-text-color, #727272); }
        .removed { color: var(--disabled-text-color, #9e9e9e); text-decoration: line-through; }
        .added { background: rgba(var(--rgb-primary-color, 3, 169, 244), 0.15); }
        .empty { color: var(--secondary-text-color, #727272); font-style: italic; }
        .text { white-space: pre-line; }
      </style>`;
    for (const day of days) this.shadowRoot.append(this._day(day));
    if (!days.length) {  // nothing changes in the planning's days: the preview's words
      const text = document.createElement("div");
      text.className = "text";
      text.textContent = this._block?.text || "";
      this.shadowRoot.append(text);
    }
  }

  _day(day) {
    const section = document.createElement("div");
    section.className = "day";
    const title = document.createElement("h4");
    title.textContent = dayTitle(day.date, this._hass);
    section.append(title);
    const before = day.before || [];
    const after = day.after || [];
    const kept = new Set(after.map(KEY));
    const known = new Set(before.map(KEY));
    const rows = [
      ...before.filter((item) => !kept.has(KEY(item))).map((item) => [item, "removed"]),
      ...after.map((item) => [item, known.has(KEY(item)) ? "" : "added"]),
    ].sort(([a], [b]) => String(a.start).localeCompare(String(b.start)));
    const list = document.createElement("ul");
    for (const [item, state] of rows) list.append(this._item(item, state));
    if (!rows.length) {
      const empty = document.createElement("li");
      empty.className = "empty";
      empty.textContent = /^fr/i.test(this._hass?.locale?.language) ? "Journée libre" : "Free day";
      list.append(empty);
    }
    section.append(list);
    return section;
  }

  _item(item, state) {
    const row = document.createElement("li");
    if (state) row.className = state;
    const time = document.createElement("span");
    time.className = "time";
    time.textContent = `${hour(item.start, this._hass)}–${hour(item.end, this._hass)}`;
    const title = document.createElement("span");
    title.textContent = item.title || "";
    row.append(time, title);
    if (item.location) {
      const place = document.createElement("span");
      place.className = "place";
      place.textContent = item.location;
      row.append(place);
    }
    return row;
  }
}

if (!customElements.get("tempo-plan-preview")) {
  customElements.define("tempo-plan-preview", TempoPlanPreview);
}
