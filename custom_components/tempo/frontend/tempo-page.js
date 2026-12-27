// Tempo's page in the sidebar (issue #77): the planning by day, a form to add or change an
// activity, the preview of what a change moves, and the history with its undo.
// It holds no rule: Home Assistant passes its requests to Tempo's backend (page.py), which applies
// a change at once or answers with a preview to confirm. The form only says beforehand what is
// known to be refused.

const TEXTS = {
  en: {
    add: "Add", history: "History", planning: "Planning", edit: "Edit", close: "Close",
    cancel: "Cancel", save: "Save", remove: "Delete", undo: "Undo", undone: "Undone", ok: "OK",
    retry: "Try again", more: "Older changes", previous: "Previous week", next: "Next week",
    personal: "Appointment", study: "Study", task: "Task", training: "Training", race: "Race",
    class: "Class", fixed: "Fixed", movable: "Movable", allDay: "All day",
    done: "done", partial: "partly done", missed: "missed",
    empty: "Nothing planned that day.", loose: "Without a time", left: "to place",
    noLength: "length missing", title: "Title", subject: "Subject", when: "When",
    atTime: "At a given time", tempo: "Tempo chooses", day: "Day", start: "Start",
    length: "Length", minutes: "Or in minutes", latest: "At the latest", total: "Total work",
    hours: "Or in hours", deadline: "To finish by", place: "Place", none: "None",
    occurrence: "Only this occurrence is changed.",
    sessionOf: "Session of a work of", until: "to finish by",
    avoid: "Not at that time", avoidWhy: "Already begun: it can no longer be moved elsewhere.",
    whole: "Change the whole work", drop: "Give up this work",
    ofWork: "Session of", setAt: "Add a session at a given time",
    change: "Change this session", takeOut: "Remove this session",
    imported: "Comes from an imported calendar: change it there.",
    raceWhy: "A race is not changed here.", closed: "Already", over: "Already over.",
    needTitle: "Give a title.", needLength: "Give a length.", needTime: "Give a day and a time.",
    needDay: "Give a day.", past: "Already past: give a time to come.",
    pastDay: "Already past: give a day to come.", tooShort: "Too soon for this length.",
    preview: "What changes", notYet: "Nothing is applied yet.", fix: "Correct", apply: "Apply",
    first: "Undo first:", never: "Cannot be undone.",
    working: "Tempo is computing the planning…", loading: "Loading…",
    unavailable: "Tempo does not answer.",
    journeys: "Journeys cannot be computed at the moment: nothing can be saved.",
    unknown: "No answer in time: the change may have been applied. Here is the current planning.",
    unsure: "Tempo does not answer: check the planning before trying again.",
    forbidden: "You may not change the Tempo planning.",
    gone: "This activity is no longer in the planning.", nothing: "Nothing to change.",
    ha: "By hand", worker: "Tempo", today: "Today",
  },
  fr: {
    add: "Ajouter", history: "Historique", planning: "Planning", edit: "Modifier", close: "Fermer",
    cancel: "Annuler", save: "Enregistrer", remove: "Supprimer", undo: "Annuler", undone: "Annulé",
    ok: "OK", retry: "Réessayer", more: "Changements plus anciens",
    previous: "Semaine précédente", next: "Semaine suivante",
    personal: "Rendez-vous", study: "Étude", task: "Tâche", training: "Entraînement",
    race: "Course", class: "Cours", fixed: "Fixe", movable: "Déplaçable", allDay: "Journée",
    done: "fait", partial: "fait en partie", missed: "manqué",
    empty: "Rien de prévu ce jour-là.", loose: "Sans horaire", left: "à placer",
    noLength: "durée manquante", title: "Titre", subject: "Matière", when: "Quand",
    atTime: "À une heure précise", tempo: "Tempo choisit", day: "Jour", start: "Début",
    length: "Durée", minutes: "Ou en minutes", latest: "Au plus tard", total: "Travail total",
    hours: "Ou en heures", deadline: "À finir pour", place: "Lieu", none: "Aucun",
    occurrence: "Seule cette occurrence est modifiée.",
    sessionOf: "Séance d'un travail de", until: "à finir pour",
    avoid: "Pas à ce moment-là", avoidWhy: "Déjà commencée : elle ne peut plus être déplacée.",
    whole: "Modifier tout le travail", drop: "Abandonner ce travail",
    ofWork: "Séance de", setAt: "Ajouter une séance à une heure précise",
    change: "Modifier cette séance", takeOut: "Retirer cette séance",
    imported: "Vient d'un agenda importé : c'est là qu'il se modifie.",
    raceWhy: "Une course ne se modifie pas ici.", closed: "Déjà", over: "Déjà passé.",
    needTitle: "Donne un titre.", needLength: "Donne une durée.",
    needTime: "Donne un jour et une heure.", needDay: "Donne un jour.",
    past: "Déjà passé : donne une heure à venir.", pastDay: "Déjà passé : donne un jour à venir.",
    tooShort: "Trop tôt pour cette durée.",
    preview: "Voici ce qui change", notYet: "Rien n'est encore appliqué.", fix: "Corriger",
    apply: "Appliquer", first: "Annule d'abord :", never: "Ne s'annule pas.",
    working: "Tempo calcule le planning…", loading: "Chargement…",
    unavailable: "Tempo ne répond pas.",
    journeys: "Les trajets ne peuvent pas être calculés pour l'instant : rien ne peut être enregistré.",
    unknown: "Pas de réponse à temps : le changement a peut-être été fait. Voici le planning actuel.",
    unsure: "Tempo ne répond pas : vérifie le planning avant de réessayer.",
    forbidden: "Tu ne peux pas modifier le planning de Tempo.",
    gone: "Cette activité n'est plus dans le planning.", nothing: "Rien à changer.",
    ha: "À la main", worker: "Tempo", today: "Aujourd'hui",
  },
};

const KINDS = ["personal", "study", "task", "training"];
const WORK = ["study", "task"];
const LENGTHS = [30, 60, 90, 120, 180];
const TOTALS = [60, 120, 240, 360, 480];
const WAITING = ["active", "planned", "to_confirm"]; // neither done nor missed

const STYLE = `
:host { display: block; min-height: 100%; background: var(--primary-background-color); color: var(--primary-text-color); font-size: 16px; line-height: 1.45; }
* { box-sizing: border-box; min-width: 0; }
.bar { display: flex; align-items: center; gap: 4px; height: var(--header-height, 56px); padding: 0 12px; background: var(--app-header-background-color, var(--primary-color)); color: var(--app-header-text-color, var(--text-primary-color)); font-size: 20px; }
.bar span { flex: 1; }
.bar button { background: none; color: inherit; padding: 0 10px; }
main { max-width: 640px; margin: 0 auto; padding: 12px 12px 96px; }
.card { background: var(--card-background-color); border: 1px solid var(--divider-color); border-radius: var(--ha-card-border-radius, 12px); padding: 12px; margin-bottom: 12px; }
h2, h3, p { margin: 0; } h2 { font-size: 20px; font-weight: 500; } h3 { font-size: 16px; font-weight: 500; }
h3::first-letter { text-transform: uppercase; }
button, input, select { font: inherit; color: inherit; }
button { min-height: 44px; border: 0; border-radius: 22px; padding: 0 16px; background: var(--secondary-background-color); cursor: pointer; }
button:disabled { opacity: 0.5; cursor: default; }
:focus-visible { outline: 3px solid var(--primary-color); outline-offset: 2px; }
.main { background: var(--primary-color); color: var(--text-primary-color); font-weight: 500; }
.flat { background: none; color: var(--primary-color); font-weight: 500; padding: 0 10px; }
.danger { color: var(--error-color); }
.soft, small { color: var(--secondary-text-color); font-size: 14px; }
.week { display: grid; grid-template-columns: 32px repeat(7, minmax(0, 1fr)) 32px; gap: 2px; margin-bottom: 8px; }
.week button { padding: 6px 0; border-radius: 12px; background: none; line-height: 1.2; font-size: 13px; color: var(--secondary-text-color); }
.week b { display: block; font-size: 18px; font-weight: 500; color: var(--primary-text-color); }
.week i { display: block; height: 5px; margin: 2px auto 0; border-radius: 3px; background: var(--primary-color); }
.week [aria-pressed="true"] { background: rgba(var(--rgb-primary-color, 3, 169, 244), 0.18); }
.week .today b { color: var(--primary-color); }
ul { list-style: none; margin: 0; padding: 0; }
.item { display: grid; grid-template-columns: 60px minmax(0, 1fr) auto; gap: 10px; width: 100%; text-align: start; align-items: center; background: none; border-radius: 10px; padding: 8px 4px; }
.item time { font-variant-numeric: tabular-nums; line-height: 1.3; } .item small { display: block; }
.item span, .line div { overflow-wrap: anywhere; }
.tag { font-size: 13px; color: var(--secondary-text-color); border: 1px solid var(--divider-color); border-radius: 10px; padding: 2px 8px; }
form, .stack { display: grid; gap: 16px; }
label, fieldset { display: grid; gap: 6px; border: 0; padding: 0; margin: 0; font-size: 14px; color: var(--secondary-text-color); }
legend { padding: 0 0 6px; }
input, select { width: 100%; min-height: 48px; border: 1px solid var(--divider-color); border-radius: 10px; background: var(--secondary-background-color); padding: 8px 12px; font-size: 16px; color: var(--primary-text-color); }
.row { display: flex; flex-wrap: wrap; gap: 8px; align-items: end; } .row button { color: var(--primary-text-color); padding: 0 14px; }
.row [aria-pressed="true"] { background: var(--primary-color); color: var(--text-primary-color); }
.row label { flex: 1 1 110px; }
.two { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
.why { color: var(--error-color); font-size: 14px; } .why:empty { display: none; }
.act { display: flex; gap: 8px; justify-content: flex-end; flex-wrap: wrap; } .act .danger { margin-inline-end: auto; }
.line { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 8px; align-items: center; padding: 10px 0; border-top: 1px solid var(--divider-color); }
.line:first-child { border: 0; } .gone { text-decoration: line-through; color: var(--secondary-text-color); }
.warn { border-color: var(--error-color); }
.say { position: fixed; inset: auto 12px 12px; max-width: 616px; margin: auto; display: flex; align-items: center; gap: 8px; padding: 6px 8px 6px 16px; border-radius: 12px; background: var(--primary-text-color); color: var(--card-background-color); z-index: 2; }
#said { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }
.say span { flex: 1; overflow-wrap: anywhere; } .say button { background: none; color: inherit; font-weight: 700; padding: 0 10px; }
`;

// Everything shown goes through it: titles come from imported calendars too.
const esc = (value) =>
  String(value ?? "").replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
const addDays = (day, count) => {
  const date = new Date(`${day}T12:00:00Z`);
  date.setUTCDate(date.getUTCDate() + count);
  return date.toISOString().slice(0, 10);
};

class TempoPage extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._view = "loading";
    this._shown = () => {
      if (document.visibilityState === "visible" && this._view === "plan") this._refresh();
    };
    const root = this.shadowRoot;
    // The spoken line stays the same element: a screen reader only tells what changes in it.
    root.innerHTML = `<style>${STYLE}</style><div id="page"></div><p id="said" role="status"></p>`;
    root.addEventListener("click", (event) => {
      const button = event.target.closest("[data-a]");
      if (button && !button.disabled) this[`_do_${button.dataset.a}`](button.dataset.v);
    });
    root.addEventListener("input", (event) => this._typed(event.target));
    root.addEventListener("submit", (event) => {
      event.preventDefault();
      this._do_save();
    });
  }

  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    const menu = this.shadowRoot.querySelector("ha-menu-button");
    if (menu) menu.hass = hass;
    if (first) this._start();
  }

  set narrow(narrow) {
    this._narrow = narrow;
    const menu = this.shadowRoot.querySelector("ha-menu-button");
    if (menu) menu.narrow = narrow;
  }

  connectedCallback() {
    document.addEventListener("visibilitychange", this._shown);
    if (this._hass) this._shown(); // shown again: the planning may have changed
  }

  disconnectedCallback() {
    document.removeEventListener("visibilitychange", this._shown);
  }

  // --- words and times (Home Assistant's language and time zone, whatever the browser's) ---

  get _t() {
    const language = String(this._hass?.locale?.language || "").split("-")[0].toLowerCase();
    return TEXTS[language] || TEXTS.en;
  }

  // « 2026-12-26T14:00 », the time on Home Assistant's clock.
  _wall(value) {
    this._clock ||= new Intl.DateTimeFormat("sv-SE", {
      dateStyle: "short",
      timeStyle: "short",
      timeZone: this._hass.config.time_zone,
    });
    return this._clock.format(new Date(value)).replace(" ", "T");
  }

  _today() {
    return this._wall(Date.now()).slice(0, 10);
  }

  _dayName(day, options = { weekday: "long", day: "numeric", month: "long" }) {
    const locale = this._hass.locale?.language;
    return new Date(`${day}T12:00:00Z`).toLocaleDateString(locale, { ...options, timeZone: "UTC" });
  }

  _long(minutes) {
    const hours = Math.floor(minutes / 60);
    const rest = minutes % 60;
    if (!hours) return `${rest} min`;
    return `${hours} h${rest ? ` ${String(rest).padStart(2, "0")}` : ""}`;
  }

  // The last day of a window: midnight closes the day before.
  _lastDay(end) {
    return this._wall(new Date(end).getTime() - 1).slice(0, 10);
  }

  // --- reading ---

  _read(operation, args) {
    return this._hass.callWS({ type: "tempo/read", operation, arguments: args });
  }

  async _start() {
    this._week = this._day = this._today();
    this._view = "loading";
    this._render();
    await this._refresh();
  }

  // The places and the state of the journeys, then the planning.
  async _refresh() {
    try {
      this._info = await this._hass.callWS({ type: "tempo/page" });
    } catch (error) {
      this._failed(error);
      return;
    }
    await this._load();
  }

  async _load() {
    const request = (this._request = {});
    const span = { start: `${this._week}T00:00`, end: `${addDays(this._week, 7)}T00:00` };
    try {
      const [plan, open] = await Promise.all([
        this._read("get_schedule", span),
        this._read("list_activities", {}),
      ]);
      if (request !== this._request) return; // another week since
      this._items = plan.items.filter((item) => item.type !== "travel");
      this._open = open.activities;
    } catch (error) {
      if (request === this._request) this._failed(error);
      return;
    }
    if (["loading", "failed", "plan"].includes(this._view)) this._show("plan");
  }

  _failed(error) {
    const t = this._t;
    this._failure = error?.code === "unauthorized" ? t.forbidden : t.unavailable;
    this._show("failed");
  }

  // The work and trainings that did not fit, as the plan says, or that miss a length.
  _loose() {
    const t = this._t;
    return this._open
      .flatMap((activity) => [activity, ...(activity.fixed_sessions || [])])
      .filter((activity) => activity.scheduling === "flexible")
      .filter((activity) => activity.unplanned_minutes || activity.duration_minutes == null)
      .map((activity) => [
        activity,
        activity.duration_minutes == null ? t.noLength : `${this._long(activity.unplanned_minutes)} ${t.left}`,
      ]);
  }

  // Why an element cannot be changed here, from what the backend says of it.
  _locked(item) {
    const t = this._t;
    if (item.source === "ical" || item.type === "class") return t.imported;
    if (item.type === "race") return t.raceWhy;
    if (!WAITING.includes(item.state)) return `${t.closed} ${t[item.state] || item.state}.`;
    if (!WORK.includes(item.type) && new Date(item.end) <= Date.now()) return t.over;
    return "";
  }

  // --- changes ---

  // Sends a change; `back` is the view a refusal or « Correct » returns to.
  async _send(message, back) {
    if (this._busy) return;
    this._busy = true;
    this._error = "";
    this._say = null;
    this._render();
    let answer = null;
    let error = null;
    try {
      answer = await this._hass.callWS(message);
    } catch (caught) {
      error = caught || {};
    }
    const t = this._t;
    // Applied or not known: the planning is read again before it is shown.
    if (!["refused", "unavailable", "unauthorized"].includes(error?.code) && !answer?.proposal_id) {
      await this._load();
    }
    this._busy = false;
    if (answer?.status === "pending_confirmation") {
      this._preview = { ...answer, back };
      this._show("preview");
      return;
    }
    if (error && (error.code === "refused" || error.code === "unavailable")) {
      this._error = error.code === "refused" ? this._sentence(error.message) : t.unsure;
      this._show(back);
      return;
    }
    if (error?.code === "unauthorized") {
      this._failed(error);
      return;
    }
    if (error) {
      this._say = { text: t.unknown }; // it may be applied: never told as a failure
    } else {
      const undo = this._undoing ? null : answer.change_id;
      this._say = answer.text ? { text: answer.text, undo } : { text: t.nothing };
    }
    this._form = null;
    if (this._view === "failed") {
      this._render(); // the planning could not be read again
      return;
    }
    if (back === "history") await this._do_history();
    else this._show("plan");
  }

  _sentence(text) {
    const said = String(text || "").trim();
    return said ? `${said[0].toUpperCase()}${said.slice(1)}${/[.!?]$/.test(said) ? "" : "."}` : "";
  }

  // What the form is worth: the change to send, null when nothing changes.
  _change() {
    const form = this._form;
    const { was } = form;
    const work = WORK.includes(form.kind) && !form.partOf;
    const edit = Boolean(form.activity);
    const args = {};
    const put = (name, value, before) => {
      if (!edit || value !== before) args[name] = value;
    };
    if (form.title.trim() || edit) put("title", form.title.trim(), was?.title);
    if (edit || form.place || form.partOf) put("place_id", form.place, was?.place);
    if (work) {
      put("duration_minutes", form.minutes, was?.minutes);
      if (form.by) put("deadline", form.by, was?.by);
      else if (was?.by) args.clear_deadline = true;
    } else if (!form.allDay) {
      put("scheduling", form.mode, was?.mode);
      const at = `${form.day}T${form.time}`;
      const switched = args.scheduling !== undefined;
      if (form.mode === "fixed") {
        if (switched || at !== `${was.day}T${was.time}`) args.start = at;
      } else if (switched || form.by !== was.by) {
        if (switched) args.window_start = this._wall(Date.now());
        args.window_end = `${addDays(form.by, 1)}T00:00`;
      }
      put("duration_minutes", form.minutes, was?.minutes);
    }
    if (!edit && form.partOf) return { name: "create_event", arguments: { part_of: form.partOf, ...args } };
    if (!edit) return { name: "create_event", arguments: { kind: form.kind, ...args } };
    if (!Object.keys(args).length) return null;
    return { name: "update_event", arguments: { activity_id: form.activity.id, ...args } };
  }

  // What is known to be refused, by field.
  _refusals() {
    const t = this._t;
    const form = this._form;
    const why = {};
    const now = this._wall(Date.now());
    const today = now.slice(0, 10);
    const done = form.activity?.done_minutes || 0;
    const { was } = form; // a deadline already short does not prevent another change
    const kept = was && form.by === was.by && form.minutes === was.minutes && form.mode === was.mode;
    const short = !kept && this._later(now, (form.minutes || 0) - done).slice(0, 10) > form.by;
    if (!form.title.trim() && (form.kind !== "study" || form.activity)) why.title = t.needTitle;
    if (form.allDay) return why;
    if (!(form.minutes > 0)) why.minutes = t.needLength;
    if (WORK.includes(form.kind) && !form.partOf) {
      if (form.by && form.by < today && form.by !== was?.by) why.by = t.pastDay;
      else if (form.by >= today && short) why.by = t.tooShort;
      return why;
    }
    if (form.mode === "fixed") {
      if (!form.day || !form.time) why.start = t.needTime;
      else if (this._endOf(form) <= now) why.start = t.past;
    } else if (!form.by) why.by = t.needDay;
    else if (form.by < today) why.by = t.pastDay;
    else if (short) why.by = t.tooShort;
    return why;
  }

  _endOf(form) {
    return this._later(`${form.day}T${form.time}`, form.minutes || 0);
  }

  // A time on the clock, some minutes later (enough to compare times of the same clock).
  _later(wall, minutes) {
    return new Date(new Date(`${wall}:00Z`).getTime() + minutes * 60000).toISOString().slice(0, 16);
  }

  // --- actions (data-a) ---

  // Only the state of the journeys: a form stays filled.
  async _do_retry() {
    if (this._view === "failed") {
      await this._start();
      return;
    }
    try {
      this._info = await this._hass.callWS({ type: "tempo/page" });
    } catch {
      return; // still what is shown
    }
    this._render();
  }

  _do_day(day) {
    this._day = day;
    this._show("plan");
  }

  _do_week(days) {
    this._week = addDays(this._week, Number(days));
    this._day = this._week;
    this._items = [];
    this._render();
    this._load();
  }

  _do_hush() {
    this._say = null;
    this._render();
  }

  _do_back() {
    this._error = "";
    this._form = null;
    this._show("plan");
    this._load();
  }

  _do_add() {
    const now = this._wall(Date.now());
    const day = this._day < now.slice(0, 10) ? now.slice(0, 10) : this._day;
    const next = Math.min(23, Number(now.slice(11, 13)) + 1);
    const time = day === now.slice(0, 10) && next > 14 ? `${next}:00` : "14:00";
    this._error = "";
    this._say = null; // its « Undo » would leave the form
    this._form = { kind: "personal", title: "", mode: "fixed", day, time, minutes: 60, by: addDays(day, 3), place: "" };
    this._show("form", "[name=title]");
  }

  // An activity read as it is now, before its form.
  async _do_open(index) {
    const item = this._items[index];
    this._item = item;
    this._error = "";
    if (this._locked(item)) {
      this._show("locked");
      return;
    }
    if (this._busy) return;
    this._busy = true;
    let found = null;
    try {
      const { activities } = await this._read("list_activities", item.part_of ? { kind: item.type } : { start: item.start, end: item.end, kind: item.type });
      const id = item.part_of || item.activity_id;
      found = activities.find((activity) => activity.id === id);
      this._part = found?.fixed_sessions?.find((session) => session.id === item.activity_id);
      if (item.part_of && !this._part) found = null;
    } catch (error) {
      this._busy = false;
      this._failed(error);
      return;
    }
    this._busy = false;
    if (!found) {
      this._say = { text: this._t.gone };
      this._show("plan");
      this._load();
      return;
    }
    this._activity = found;
    if (WORK.includes(item.type)) this._show("session");
    else this._edit(found);
  }

  _do_loose(id) {
    this._item = null;
    const all = this._open.flatMap((activity) => [activity, ...(activity.fixed_sessions || [])]);
    this._edit(all.find((activity) => activity.id === id));
  }

  _do_whole() {
    this._edit(this._activity);
  }

  _do_part() {
    this._edit(this._part);
  }

  _do_takeOut() {
    this._cancel(this._part.id, "session");
  }

  // A session of the work shown, at a day and time of the user's.
  _do_setAt() {
    const { id, kind, title, place_id } = this._view === "form" ? this._form.activity : this._activity;
    this._do_add();
    Object.assign(this._form, { partOf: id, kind, title, place: place_id || "", minutes: 120 });
    this._show("form");
  }

  _edit(activity) {
    const start = this._wall(activity.planned_start || activity.held_at || activity.window_start);
    const was = {
      title: activity.title,
      place: activity.place_id || "",
      mode: activity.part_of ? "fixed" : activity.scheduling,
      day: start.slice(0, 10),
      time: start.slice(11),
      minutes: activity.duration_minutes,
      by: activity.window_end ? this._lastDay(activity.window_end) : "",
    };
    this._error = "";
    this._say = null;
    this._form = { ...was, was, activity, kind: activity.kind, partOf: activity.part_of, allDay: activity.all_day };
    this._show("form");
  }

  _do_kind(kind) {
    const minutes = kind === "study" ? 240 : kind === "task" ? 120 : 60;
    Object.assign(this._form, { kind, minutes, mode: kind === "training" ? "flexible" : "fixed" });
    this._render();
  }

  _do_mode(mode) {
    this._form.mode = mode;
    if (mode === "flexible" && this._form.by < this._today()) this._form.by = addDays(this._today(), 3);
    this._render();
  }

  _do_minutes(minutes) {
    this._form.minutes = Number(minutes);
    this._render();
  }

  _do_save() {
    if (!this._savable()) return;
    const change = this._change();
    if (!change) {
      this._do_back();
      return;
    }
    if (change.arguments.start) {
      this._day = this._form.day;
      if (this._day < this._week || this._day >= addDays(this._week, 7)) this._week = this._day;
    }
    this._undoing = false;
    this._send({ type: "tempo/submit", ...change }, "form");
  }

  _do_remove() {
    this._cancel(this._form.activity.id, "form");
  }

  _do_drop() {
    this._cancel(this._activity.id, "session");
  }

  _cancel(activity, back) {
    this._undoing = false;
    this._send({ type: "tempo/submit", name: "cancel_event", arguments: { activity_id: activity } }, back);
  }

  _do_avoid() {
    const { activity_id, start, end } = this._item; // as shown, whatever a re-plan did since
    this._undoing = false;
    this._send({ type: "tempo/avoid", activity_id, start, end }, "session");
  }

  _do_undo(change) {
    this._undoing = true;
    const back = this._view === "history" ? "history" : "plan";
    this._send({ type: "tempo/submit", name: "undo_change", arguments: { change_id: change } }, back);
  }

  _do_fix() {
    this._show(this._preview.back); // nothing to tell Tempo: the next change replaces it
  }

  _do_apply() {
    const { proposal_id, back } = this._preview;
    this._send({ type: "tempo/confirm", proposal_id }, back);
  }

  async _do_history() {
    this._error = "";
    await this._older(null);
  }

  _do_more() {
    this._older(this._history.entries.at(-1).at);
  }

  async _older(before) {
    try {
      const page = await this._read("get_history", before ? { before } : {});
      const earlier = before ? this._history.entries : [];
      this._history = { entries: [...earlier, ...page.entries], more: page.more };
      this._show("history");
    } catch (error) {
      this._failed(error);
    }
  }

  // Typing keeps the field: only what depends on it is written again.
  _typed(field) {
    const form = this._form;
    if (!form || !field.name) return;
    if (field.name === "minutes") form.minutes = Math.round(Number(field.value));
    else if (field.name === "hours") form.minutes = Math.round(Number(field.value) * 60);
    else form[field.name] = field.value;
    for (const chip of this.shadowRoot.querySelectorAll("[data-a=minutes]")) {
      chip.setAttribute("aria-pressed", Number(chip.dataset.v) === form.minutes);
    }
    this._check();
  }

  _savable() {
    return this._info.journeys && !this._busy && !Object.keys(this._refusals()).length;
  }

  _check() {
    const why = this._refusals();
    for (const line of this.shadowRoot.querySelectorAll("[data-why]")) {
      line.textContent = why[line.dataset.why] || "";
    }
    this.shadowRoot.querySelector("[data-a=save]").disabled = !this._savable();
  }

  // --- drawing ---

  _show(view, focus) {
    this._view = view;
    this._render(focus);
  }

  _render(focus) {
    const t = this._t;
    const root = this.shadowRoot;
    const last = root.activeElement;
    const again = last?.dataset?.a && `[data-a="${last.dataset.a}"][data-v="${last.dataset.v || ""}"]`;
    const history = this._view === "history";
    const ready = !["loading", "failed"].includes(this._view);
    root.querySelector("#page").innerHTML = `<div class="bar"><ha-menu-button></ha-menu-button><span>${history ? t.history : "Tempo"}</span>
      ${ready ? (history ? this._button("back", "", t.planning) : this._button("history", "", t.history)) : ""}</div>
      <main aria-busy="${Boolean(this._busy)}">
      ${ready && !this._info.journeys ? `<div class="card warn">${t.journeys} ${this._button("retry", "", t.retry, "flat")}</div>` : ""}
      ${this[`_draw_${this._view}`]()}</main>
      ${this._busy ? `<div class="say"><span>${t.working}</span></div>` : this._message()}`;
    root.querySelector("#said").textContent = this._busy ? t.working : this._error || this._say?.text || "";
    const menu = root.querySelector("ha-menu-button");
    menu.hass = this._hass;
    menu.narrow = this._narrow;
    if (this._busy) for (const field of root.querySelectorAll("main button, main input, main select, .bar button")) field.disabled = true;
    else if (this._view === "form") this._check();
    if (this._view === "preview") this._drawPlan(root.querySelector("#plan"));
    if (focus || again) root.querySelector(focus || again)?.focus();
  }

  _button(action, value, text, style = "", more = "") {
    return `<button type="button" class="${style}" data-a="${action}" data-v="${esc(value)}" ${more}>${esc(text)}</button>`;
  }

  _choice(action, value, text, chosen) {
    return this._button(action, value, text, "", `aria-pressed="${chosen}"`);
  }

  _message() {
    if (!this._say) return "";
    const { text, undo } = this._say;
    return `<div class="say"><span>${esc(text)}</span>
      ${undo && this._info.journeys ? this._button("undo", undo, this._t.undo) : ""}${this._button("hush", "", this._t.ok)}</div>`;
  }

  _alert() {
    return this._error ? `<p class="why">${esc(this._error)}</p>` : "";
  }

  _draw_loading() {
    return `<p class="soft">${this._t.loading}</p>`;
  }

  _draw_failed() {
    return `<div class="card stack"><p>${esc(this._failure)}</p><div class="act">${this._button("retry", "", this._t.retry, "main")}</div></div>`;
  }

  _on(item, day) {
    return this._wall(item.start).slice(0, 10) <= day && this._lastDay(item.end) >= day;
  }

  _draw_plan() {
    const t = this._t;
    const items = this._items || [];
    const today = this._today();
    const days = Array.from({ length: 7 }, (_, i) => addDays(this._week, i)).map((day) => {
      const count = items.filter((item) => this._on(item, day)).length;
      return `<button type="button" class="${day === today ? "today" : ""}" data-a="day" data-v="${day}" aria-pressed="${day === this._day}" aria-label="${esc(this._dayName(day))}">
        ${esc(this._dayName(day, { weekday: "short" }))}<b>${Number(day.slice(8))}</b><i style="width:${Math.min(28, count * 7)}px"></i></button>`;
    });
    const arrow = (count, sign, name) => `<button type="button" data-a="week" data-v="${count}" aria-label="${name}">${sign}</button>`;
    const rows = items.flatMap((item, index) => (this._on(item, this._day) ? [this._row(item, index)] : []));
    const loose = this._loose();
    return `${this._error ? `<div class="card warn">${this._alert()}</div>` : ""}
      <div class="card"><div class="week">${arrow(-7, "‹", t.previous)}${days.join("")}${arrow(7, "›", t.next)}</div>
      <h3>${esc(this._dayName(this._day))}</h3>
      ${rows.length ? `<ul>${rows.join("")}</ul>` : `<p class="soft">${t.empty}</p>`}</div>
      ${loose.length ? `<div class="card"><h3>${t.loose}</h3><ul>${loose
        .map(([activity, why]) => `<li><button type="button" class="item" data-a="loose" data-v="${esc(activity.id)}"><time>–</time><span>${esc(activity.title)}<small>${t[activity.kind]}</small></span><span class="tag">${esc(why)}</span></button></li>`)
        .join("")}</ul></div>` : ""}
      <div class="act">${this._button("add", "", t.add, "main")}</div>`;
  }

  _row(item, index) {
    const t = this._t;
    const hours = item.all_day
      ? `<small>${t.allDay}</small>`
      : `${this._wall(item.start).slice(11)}<small>${this._wall(item.end).slice(11)}</small>`;
    const state = WAITING.includes(item.state) ? (item.fixed ? t.fixed : t.movable) : t[item.state] || item.state;
    const where = item.location ? ` · ${esc(item.location)}` : "";
    return `<li><button type="button" class="item" data-a="open" data-v="${index}"><time>${hours}</time>
      <span>${esc(item.title)}<small>${t[item.type] || esc(item.type)}${where}</small></span><span class="tag">${esc(state)}</span></button></li>`;
  }

  _heading(item) {
    const day = this._dayName(this._wall(item.start).slice(0, 10));
    const hours = item.all_day ? "" : `, ${this._wall(item.start).slice(11)} – ${this._wall(item.end).slice(11)}`;
    return `<div><h2>${esc(item.title)}</h2><p class="soft">${esc(day)}${hours}${item.location ? ` · ${esc(item.location)}` : ""}</p></div>`;
  }

  _draw_locked() {
    return `<div class="card stack">${this._heading(this._item)}<p>${esc(this._locked(this._item))}</p>
      <div class="act">${this._button("back", "", this._t.close, "flat")}</div></div>`;
  }

  _draw_session() {
    const t = this._t;
    const activity = this._activity;
    const begun = new Date(this._item.start) <= Date.now();
    const able = this._info.journeys ? "" : "disabled";
    const by = activity.window_end ? `, ${t.until} ${esc(this._dayName(this._lastDay(activity.window_end)))}` : "";
    const total = activity.duration_minutes ? this._long(activity.duration_minutes) : t.noLength;
    const what = this._part ? `${t.ofWork} « ${esc(activity.title)} »` : `${t.sessionOf} ${total}`;
    const own = this._part
      ? `${this._button("part", "", t.change, "main")}${this._button("takeOut", "", t.takeOut, "", able)}`
      : `${this._button("avoid", "", t.avoid, "main", begun ? "disabled" : able)}${begun ? `<p class="why">${t.avoidWhy}</p>` : ""}`;
    return `<div class="card stack">${this._heading(this._item)}<p>${what}${by}.</p>${this._alert()}
      ${own}${this._button("setAt", "", t.setAt, "", able)}
      ${this._button("whole", "", t.whole)}${this._button("drop", "", t.drop, "danger", able)}
      <div class="act">${this._button("back", "", t.close, "flat")}</div></div>`;
  }

  _draw_form() {
    const t = this._t;
    const form = this._form;
    const work = WORK.includes(form.kind) && !form.partOf;
    const why = (name) => `<p class="why" data-why="${name}" role="status"></p>`;
    const chips = (list) => list.map((m) => this._choice("minutes", m, this._long(m), form.minutes === m)).join("");
    const length = (legend, list, name, label, value, step) =>
      `<fieldset><legend>${legend}</legend><div class="row">${chips(list)}<label>${label}<input type="number" inputmode="decimal" name="${name}" min="${step}" step="${step}" value="${value}"></label></div>${why("minutes")}</fieldset>`;
    const by = (label) => `<label>${label}<input type="date" name="by" value="${esc(form.by)}">${why("by")}</label>`;
    const fixed = form.mode === "fixed";
    let time = "";
    if (work) {
      time = length(t.total, TOTALS, "hours", t.hours, form.minutes ? form.minutes / 60 : "", "any") + by(t.deadline);
    } else if (!form.allDay) {
      const modes = `<div class="row">${this._choice("mode", "fixed", t.atTime, fixed)}${this._choice("mode", "flexible", t.tempo, !fixed)}</div>`;
      time = `${form.partOf ? "" : `<fieldset><legend>${t.when}</legend>${modes}</fieldset>`}
        ${fixed ? `<div><div class="two"><label>${t.day}<input type="date" name="day" value="${esc(form.day)}"></label><label>${t.start}<input type="time" name="time" value="${esc(form.time)}"></label></div>${why("start")}</div>` : by(t.latest)}
        ${length(t.length, LENGTHS, "minutes", t.minutes, form.minutes || "", 5)}`;
    }
    const places = [{ id: "", name: t.none }, ...this._info.places];
    if (!places.some((place) => place.id === form.place)) places.push({ id: form.place, name: form.place });
    const kinds = KINDS.map((kind) => this._choice("kind", kind, t[kind], kind === form.kind)).join("");
    return `<form class="card" novalidate><h2>${form.activity ? t.edit : t.add}</h2>
      ${form.activity ? (form.activity.series_id ? `<p class="soft">${t.occurrence}</p>` : "") : form.partOf ? "" : `<div class="row">${kinds}</div>`}
      <label>${form.kind === "study" && !form.partOf ? t.subject : t.title}<input name="title" autocomplete="off" maxlength="300" value="${esc(form.title)}">${why("title")}</label>
      ${time}
      <label>${t.place}<select name="place">${places.map((p) => `<option value="${esc(p.id)}" ${p.id === form.place ? "selected" : ""}>${esc(p.name)}</option>`).join("")}</select></label>
      ${this._alert()}
      ${work && form.activity ? this._button("setAt", "", t.setAt, "", this._info.journeys ? "" : "disabled") : ""}
      <div class="act">${form.activity ? this._button("remove", "", work ? t.drop : form.partOf ? t.takeOut : t.remove, "danger", this._info.journeys ? "" : "disabled") : ""}
      ${this._button("back", "", t.cancel, "flat")}${this._button("save", "", t.save, "main")}</div></form>`;
  }

  _draw_preview() {
    const t = this._t;
    const problems = this._preview.problems.map((problem) => `<p class="why">${esc(this._sentence(problem))}</p>`);
    return `<div class="card stack"><div><h2>${t.preview}</h2><p class="soft">${t.notYet}</p></div>${problems.join("")}
      <div id="plan"></div><div class="act">${this._button("fix", "", this._undoing ? t.cancel : t.fix, "flat")}${this._button("apply", "", t.apply, "main")}</div></div>`;
  }

  // The element that draws Tempo's previews in Lia's card too (tempo-plan-preview.js).
  _drawPlan(slot) {
    const plan = document.createElement("tempo-plan-preview");
    plan.hass = this._hass;
    plan.block = { data: { days: this._preview.days }, text: this._preview.text };
    slot.append(plan);
  }

  _draw_history() {
    const t = this._t;
    const { entries, more } = this._history;
    const lines = entries.map((entry) => {
      const [day, time] = this._wall(entry.at).split("T");
      const who = t[entry.actor] || { lia: "Lia", assistant: "Lia", claude: "Claude" }[entry.actor] || entry.actor;
      const when = `${esc(who)}, ${esc(this._dayName(day, { weekday: "short", day: "numeric", month: "short" }))} ${time}`;
      const first = entry.undo_first ? `<small>${t.first} ${esc(entry.undo_first.text)}</small>` : "";
      let side = "";
      if (entry.undone_at) side = `<span class="tag">${t.undone}</span>`;
      else if (entry.undoable) side = this._button("undo", entry.id, t.undo, "flat", this._info.journeys ? "" : "disabled");
      else if (!entry.undo_first) side = `<small>${t.never}</small>`;
      return `<li class="line"><div><span class="${entry.undone_at ? "gone" : ""}">${esc(entry.text)}</span><br><small>${when}</small>${first ? `<br>${first}` : ""}</div>${side}</li>`;
    });
    return `<div class="card">${this._alert()}<ul>${lines.join("")}</ul>${more ? `<div class="act">${this._button("more", "", t.more, "flat")}</div>` : ""}</div>`;
  }
}

if (!customElements.get("tempo-page")) customElements.define("tempo-page", TempoPage);
