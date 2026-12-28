import assert from "node:assert/strict";
import { test } from "node:test";
import vm from "node:vm";
import { bundle } from "../scripts/bundle.mjs";
import { mhpBytes } from "../src/media-hub-panel/base.js";
import { mhpCalendar, mhpCalendarClick, mhpDayDiff } from "../src/media-hub-panel/calendar.js";
import { mhxPerson } from "../src/media-hub-panel/extras.js";
import en from "../src/media-hub-panel/i18n/en.js";
import { MEDIA_HUB_PHONE_CSS } from "../src/media-hub-panel/phone.js";
import { MHP_STYLES } from "../src/media-hub-panel/styles.js";

test("rating stars use #f5c518 and rating text uses primary-text-color", () => {
  assert.match(MHP_STYLES, /\.art \.score svg \{[^}]*fill:\s*#f5c518;/);
  assert.match(MHP_STYLES, /\.rating \.ic \{[^}]*fill:\s*#f5c518;/);
  assert.match(MHP_STYLES, /\.rating \{[^}]*color:\s*var\(--primary-text-color\);/);
  assert.doesNotMatch(MHP_STYLES, /#e8a400/);
  assert.doesNotMatch(MHP_STYLES, /\.art \.score svg \{[^}]*--warning-color/);
});

test("person filmography keeps literal dollar patterns in role", () => {
  const panel = {
    _poster: (item) => `<button type="button">${item.title}</button>`,
  };
  const det = {
    person: {
      name: "Alex",
      titles: [{ id: 1, type: "movie", title: "Film", role: "Agent $& / $1" }],
    },
  };
  const html = mhxPerson(panel, det, en);
  assert.match(html, /<span class="role">Agent \$&amp; \/ \$1<\/span><\/button>/);
});

test("mhpBytes guards non-finite and negative values", () => {
  assert.equal(mhpBytes(Number.NaN), "0 B");
  assert.equal(mhpBytes(Number.POSITIVE_INFINITY), "0 B");
  assert.equal(mhpBytes(-42), "0 B");
  assert.equal(mhpBytes(1536), "1.50 KiB");
});

test("calendar falls back on invalid now, handles DST shift and filters agenda range", () => {
  const panel = { _lang: () => "en" };
  const invalid = mhpCalendar(panel, { now: "invalid-date", upcoming: [] }, en);
  assert.match(invalid, /class="cal"/);
  assert.equal(mhpDayDiff("2026-10-26", "2026-10-24"), 2);
  const ranged = { _lang: () => "en" };
  const data = {
    now: "2026-12-29",
    days: 5,
    upcoming: [
      { app: "radarr", date: "2026-12-20", title: "Past Film" },
      { app: "radarr", date: "2026-12-30", title: "In Range" },
      { app: "radarr", date: "2027-01-20", title: "Too Far" },
      { app: "lidarr", title: "Undated Album" },
    ],
  };
  mhpCalendar(ranged, data, en);
  mhpCalendarClick(ranged, "agenda");
  const html = mhpCalendar(ranged, data, en);
  assert.match(html, /In Range/);
  assert.match(html, /Undated Album/);
  assert.doesNotMatch(html, /Past Film/);
  assert.doesNotMatch(html, /Too Far/);
});

test("calendar titles match whatever their punctuation and spaces", () => {
  const panel = {
    _lang: () => "en",
    _rows: { movies: [{ id: 1, type: "movie", title: "S.W.A.T.", poster: "/abc001.jpg" }] },
  };
  const html = mhpCalendar(panel, { now: "2026-12-29", upcoming: [{ app: "radarr", date: "2026-12-29", title: "SWAT" }] }, en);
  assert.match(html, /abc001\.jpg/);
});

test("phone CSS keeps folded header aligned under notch inset", () => {
  assert.match(MEDIA_HUB_PHONE_CSS, /\.pf-fold\s*\{[^}]*margin-top:calc\(-1 \* var\(--ph-t,0px\)\);/);
  // The page scrolls, not the padded element around the panel: stuck above 0, the bar would go under the notch.
  assert.doesNotMatch(MEDIA_HUB_PHONE_CSS, /\.pf-fold\s*\{[^}]*[ ;]top:/);
});

test("bundled mhpTotalFree deduplicates identical bind-mounts and matching free-only entries", () => {
  const src = bundle("src/media-hub-panel/index.js");
  const fnMatch = src.match(/const mhpSize = [\s\S]*?const mhpTotalFree =[\s\S]*?\n\};/);
  assert.ok(fnMatch, "mhpTotalFree helper found");
  const totalFree = vm.runInNewContext(`${fnMatch[0]}\nmhpTotalFree`);
  assert.equal(
    totalFree([
      { path: "/data", free: 200, total: 500, unit: "GB" },
      { path: "/config", free: 200, total: 500, unit: "GB" },
      { path: "/sab", free: 200, total: null, unit: "GB" },
    ]),
    "200 GB",
  );
  assert.equal(
    totalFree([
      { path: "/vol1", free: 200, total: 500, unit: "GB" },
      { path: "/vol2", free: 300, total: 1000, unit: "GB" },
    ]),
    "500 GB",
  );
});
