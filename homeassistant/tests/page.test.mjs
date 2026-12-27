// The logic of the Tempo page (frontend/tempo-page.js) with a stub DOM: what it draws is the HTML
// it writes. Run by test_page.py::test_the_page_s_script.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";

const SCRIPT = new URL("../../custom_components/tempo/frontend/tempo-page.js", import.meta.url);
const HOUR = 3600000;
const at = (hours) => new Date(Date.now() + hours * HOUR).toISOString();

class Root {
  parts = {};
  addEventListener() {}
  querySelector(selector) {
    return (this.parts[selector] ||= { dataset: {}, focus() {} });
  }
  querySelectorAll() {
    return [];
  }
}
let Page;
vm.runInThisContext(`(function (HTMLElement, document, customElements) {${readFileSync(SCRIPT, "utf8")}})`)(
  class {
    attachShadow() {
      this.shadowRoot = new Root();
    }
  },
  { visibilityState: "visible", addEventListener() {}, removeEventListener() {} },
  { get() {}, define: (_, element) => (Page = element) },
);

const APPOINTMENT = {
  type: "personal", activity_id: "a", title: "<img src=x>", start: at(24), end: at(25), state: "active", fixed: true,
};
const ACTIVITY = {
  id: "a", kind: "personal", title: "Dentiste", scheduling: "fixed", window_start: at(24), window_end: at(25),
  planned_start: at(24), duration_minutes: 60, sessions: [], place_id: null,
};

// The page once loaded; `answers` replaces what Home Assistant answers, by command or operation.
async function open(answers = {}) {
  const sent = [];
  const all = {
    "tempo/page": { places: [], journeys: true },
    get_schedule: { items: [APPOINTMENT] },
    list_activities: { activities: [ACTIVITY] },
    ...answers,
  };
  const page = new Page();
  page.hass = {
    locale: { language: "en" },
    config: { time_zone: "Europe/Brussels" },
    async callWS(message) {
      sent.push(message);
      const answer = all[message.operation || message.type];
      if (answer instanceof Error) throw Object.assign(answer, { code: answer.message });
      return answer;
    },
  };
  await settled();
  return { page, sent, all, drawn: () => page.shadowRoot.parts["#page"].innerHTML };
}
const settled = () => new Promise((resolve) => setTimeout(resolve, 5));

test("a title is shown as text", async () => {
  const { drawn } = await open({ list_activities: { activities: [{ ...ACTIVITY, scheduling: "flexible", unplanned_minutes: 60, title: "<b>x" }] } });
  assert.match(drawn(), /&#60;b&#62;x/);
  assert.doesNotMatch(drawn(), /<img|<b>x/);
});

test("without a time: what the plan says it could not place, or a missing length", async () => {
  const work = { ...ACTIVITY, kind: "study", scheduling: "flexible", remaining_minutes: 1200 };
  const { page } = await open({
    list_activities: {
      activities: [
        { ...work, id: "spread" }, // its rest is only placed later
        { ...work, id: "short", unplanned_minutes: 90 },
        { ...work, id: "unknown", duration_minutes: null },
        ACTIVITY,
      ],
    },
  });
  assert.deepEqual(page._loose().map(([activity, why]) => [activity.id, why]), [
    ["short", "1 h 30 to place"],
    ["unknown", "length missing"],
  ]);
});

test("an activity that cannot be read leaves a page that can try again", async () => {
  const { page, all, drawn } = await open();
  all.list_activities = new Error("unavailable");
  await page._do_open("0");
  assert.equal(page._view, "failed");
  assert.doesNotMatch(drawn(), /computing/);
});

test("trying the journeys again keeps the form", async () => {
  const { page, all, drawn } = await open({ "tempo/page": { places: [], journeys: false } });
  page._do_add();
  page._form.title = "Dentiste";
  assert.equal(page._savable(), false);
  all["tempo/page"] = { places: [], journeys: true };
  await page._do_retry();
  assert.match(drawn(), /value="Dentiste"/);
  assert.equal(page._savable(), true);
});

test("what would be refused keeps Save disabled", async () => {
  const { page } = await open();
  page._do_add();
  const form = page._form;
  assert.ok(page._refusals().title);
  form.title = "Dentiste";
  assert.deepEqual(page._refusals(), {});
  form.day = "2020-01-01";
  assert.ok(page._refusals().start);
  page._do_kind("study");
  form.by = page._today();
  form.minutes = 60000;
  assert.ok(page._refusals().by);
  form.by = "";
  assert.deepEqual(page._refusals(), {});
  form.minutes = 0;
  assert.ok(page._refusals().minutes);
});

test("work whose deadline is already short can still be renamed", async () => {
  const work = { ...ACTIVITY, kind: "study", scheduling: "flexible", duration_minutes: 6000, window_end: at(0) };
  const { page } = await open({ list_activities: { activities: [work] } });
  page._do_loose("a");
  page._form.title = "Analyse";
  assert.deepEqual(page._refusals(), {});
  page._form.minutes = 6060;
  assert.ok(page._refusals().by);
});

test("a change sends only the fields changed", async () => {
  const { page, sent, all } = await open();
  await page._do_open("0");
  assert.equal(page._change(), null);
  page._form.title = "Dentiste (contrôle)";
  all["tempo/submit"] = { status: "completed", change_id: "c", text: "Fait." };
  page._do_save();
  page._do_save(); // a double press
  await settled();
  assert.deepEqual(sent.filter((message) => message.type === "tempo/submit"), [
    { type: "tempo/submit", name: "update_event", arguments: { activity_id: "a", title: "Dentiste (contrôle)" } },
  ]);
  assert.equal(page._view, "plan");
  assert.deepEqual(page._say, { text: "Fait.", undo: "c" });
  page._do_add(); // its « Undo » would leave the form
  assert.equal(page._say, null);
});

test("a refusal keeps the form, a lost answer is never told as a failure", async () => {
  const { page, all, drawn } = await open();
  page._do_add();
  page._form.title = "Dentiste";
  all["tempo/submit"] = Object.assign(new Error("refused"), {});
  page._do_save();
  await settled();
  assert.equal(page._view, "form");
  assert.match(drawn(), /class="why">Refused\./);
  all["tempo/submit"] = new Error("unknown");
  page._do_save();
  await settled();
  assert.equal(page._view, "plan");
  assert.match(page._say.text, /may have been applied/);
});

test("a preview is corrected or applied", async () => {
  const { page, sent, all } = await open();
  page._drawPlan = () => {};
  page._do_add();
  page._form.title = "Dentiste";
  all["tempo/submit"] = { status: "pending_confirmation", proposal_id: "p", text: "", problems: [], days: [] };
  page._do_save();
  await settled();
  assert.equal(page._view, "preview");
  page._do_fix();
  assert.equal(page._form.title, "Dentiste");
  page._show("preview");
  all["tempo/confirm"] = { status: "completed", change_id: "c", text: "Fait." };
  page._do_apply();
  await settled();
  assert.deepEqual(sent.find((message) => message.type === "tempo/confirm"), { type: "tempo/confirm", proposal_id: "p" });
  assert.equal(page._view, "plan");
});

test("a session of a work is added, changed and removed at a time", async () => {
  const session = {
    ...ACTIVITY, id: "s", kind: "study", title: "Annales", scheduling: "flexible", part_of: "w", place_id: "campus",
  };
  const work = {
    ...ACTIVITY, id: "w", kind: "study", title: "Chimie", scheduling: "flexible", duration_minutes: 600,
    window_end: at(240), fixed_sessions: [session],
  };
  const item = { ...APPOINTMENT, type: "study", activity_id: "s", part_of: "w", fixed: false, state: "planned", title: "Annales" };
  const { page, all, sent, drawn } = await open({
    get_schedule: { items: [item] }, list_activities: { activities: [work] },
  });
  await page._do_open("0");
  assert.match(drawn(), /Session of « Chimie »/);
  assert.doesNotMatch(drawn(), /data-a="avoid"/);
  page._do_part();
  assert.doesNotMatch(drawn(), /data-a="mode"|name="by"/);
  page._form.minutes = 90;
  assert.deepEqual(page._change(), { name: "update_event", arguments: { activity_id: "s", duration_minutes: 90 } });
  page._do_whole(); // offered in the form of the whole work too
  assert.match(drawn(), /data-a="setAt"/);
  page._do_setAt();
  Object.assign(page._form, { title: "Révision", day: "2099-01-02", time: "09:00" });
  assert.deepEqual(page._refusals(), {});
  const { name, arguments: args } = page._change();
  assert.equal(name, "create_event");
  assert.deepEqual(args, {
    part_of: "w", title: "Révision", place_id: "", scheduling: "fixed", start: "2099-01-02T09:00", duration_minutes: 120,
  });
  all["tempo/submit"] = { status: "completed", change_id: "c", text: "Fait." };
  page._do_takeOut();
  await settled();
  assert.deepEqual(sent.find((message) => message.type === "tempo/submit").arguments, { activity_id: "s" });
});
