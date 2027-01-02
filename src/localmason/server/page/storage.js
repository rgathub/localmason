// The Storage page, for admins: package caches and LocalMason's own images, and what may go.

import { call, repeat } from "./api.js";
import { rowsOf } from "./builds.js";
import {
  age,
  arrange,
  ask,
  day,
  el,
  oneAtATime,
  oneLine,
  say,
  section,
  setText,
  setTime,
  size,
  table,
  tableRow,
} from "./dom.js";
import { sender } from "./users.js";

const BUSY = 2000; // milliseconds between two looks while something is cleared or measured
const IDLE = 10_000;
const LONG = 300_000; // for deleting an image, which can take Docker minutes

const CACHES = ["Project", "Size", "Last used", "Actions"];
const IMAGES = ["Image", "Size", "Made", "State", "Actions"];
const CLEARING = "is cleared once no build uses it";
const SHARED = "the package cache that all projects share";

const sizeOf = (bytes) => (bytes === null ? "not measured yet" : size(bytes));

// A size as part of a question.
const large = (bytes) => (bytes === null ? "of a size that is not known yet" : size(bytes));

// The part of its ID by which Docker shows an image.
const shortId = (image) => image.id.slice("sha256:".length, "sha256:".length + 12);

// An image in a sentence, with all its names, as all of them go.
function nameOf(image) {
  return image.names.length
    ? image.names.map(oneLine).join(" and ")
    : `the image ${shortId(image)} without a name`;
}

// The same at the start of a sentence. A name stays as it is.
const capital = (text) => text.replace(/^the /, "The ");

// A button that deletes what is at a path of the API, after a question. busy is its text until the
// server has answered. problem is the place for a refusal, and what names it in there.
function deleteButton({ text, label, busy, question, sure, path, what, done, problem, view }) {
  const button = el("button", { type: "button", className: "quiet", "aria-label": label }, text);
  button.addEventListener(
    "click",
    oneAtATime(async () => {
      const heading = button.closest("section").querySelector("h2");
      setText(problem, "");
      const yes = await ask(question(), sure);
      if (!button.isConnected || button.closest("[hidden]")) {
        heading.focus({ preventScroll: true }); // it went during the question
      }
      if (!yes) {
        return;
      }
      button.setAttribute("aria-disabled", "true");
      setText(button, busy);
      let message = "";
      try {
        await view.send("DELETE", path, undefined, LONG);
      } catch (error) {
        if (error.status === undefined) {
          throw error;
        }
        const reason = oneLine(error.message);
        // Without an answer, or if Docker or a proxy fails, it can have been done all the same.
        const unsure = error.status === 0 || (error.status >= 500 && !error.retryAfter);
        message = unsure
          ? `It is not known whether ${what} was ${done}: ${reason}`
          : `${capital(what)} was not ${done}: ${reason}`;
      } finally {
        button.setAttribute("aria-disabled", "false");
        setText(button, text);
      }
      if (view.isGone()) {
        return;
      }
      if (message) {
        setText(problem, message);
      } else {
        say(`${capital(what)} ${done === "deleted" ? "is deleted" : CLEARING}.`);
      }
      view.look();
    }),
  );
  return button;
}

function cacheRow(cache, problem, view) {
  const { project } = cache;
  let now = cache;
  const what = `the package cache of ${project}`;
  const bytes = el("span", { className: "size" });
  const unknown = el("span", { className: "hint" }, "no longer in the configuration");
  const time = el("time");
  const never = el("span", null, "not known");
  const waits = el("span", null, CLEARING);
  const clear = deleteButton({
    text: "Clear",
    label: `Clear ${what}`,
    busy: "Clearing…",
    question: () =>
      `Clear ${what}, ${large(now.size)}? ` +
      (now.configured
        ? "Builds that run go on, and it is cleared once none uses it. New builds of the project " +
          "wait until then. The next one downloads its packages again."
        : "The project is no longer in the configuration."),
    sure: "Clear it",
    path: `/storage/caches/${encodeURIComponent(project)}`,
    what,
    done: "cleared",
    problem,
    view,
  });
  return {
    row: tableRow(CACHES, [
      [el("span", { className: "long" }, project), " ", unknown],
      bytes,
      [time, never],
      [clear, waits],
    ]),
    set(latest) {
      now = latest;
      setText(bytes, sizeOf(now.size));
      unknown.hidden = now.configured;
      time.hidden = !now.last_used;
      never.hidden = Boolean(now.last_used);
      if (now.last_used) {
        setTime(time, now.last_used, `${age(now.last_used)} ago`);
      }
      clear.hidden = now.clearing;
      waits.hidden = !now.clearing;
    },
  };
}

function imageRow(image, problem, view) {
  const what = nameOf(image);
  const kind = { server: "for the server", build: "for builds" }[image.kind];
  const state = el("span", { className: "long" });
  const remove = deleteButton({
    text: "Delete",
    label: `Delete ${what}`,
    busy: "Deleting…",
    question: () =>
      `Delete ${what}, ${size(image.size)}? It cannot be brought back, only built again.`,
    sure: "Delete it",
    path: `/storage/images/${image.id}`,
    what,
    done: "deleted",
    problem,
    view,
  });
  return {
    row: tableRow(IMAGES, [
      el(
        "span",
        { className: "names" },
        (image.names.length ? image.names : ["no name"]).map((name) =>
          el("span", { className: "long" }, oneLine(name)),
        ),
        el("span", { className: "hint" }, [kind, shortId(image)].filter(Boolean).join(" · ")),
      ),
      el("span", { className: "size" }, size(image.size)),
      day(image.created_at),
      state,
      remove,
    ]),
    set({ kept }) {
      setText(state, kept === null ? "can be deleted" : `kept: ${oneLine(kept)}`);
      remove.hidden = kept !== null;
    },
  };
}

// A table, or a text in its place. show(rows, empty) fills it, with the text for no rows.
function list(label, columns) {
  const none = el("p", null, "Loading…");
  const rows = table(label, columns, []);
  rows.hidden = true;
  return {
    content: [none, rows],
    show(wanted, empty) {
      setText(none, empty);
      none.hidden = wanted.length > 0;
      rows.hidden = !wanted.length;
      arrange(rows.tBodies[0], wanted);
    },
  };
}

// The view. refresh asks again who is signed in, and shows what they may see.
export function storagePage(main, { refresh }) {
  const heading = el("h1", { tabIndex: -1 }, "Storage");
  const { send } = sender(heading, refresh);
  let gone = false;
  const view = { send, isGone: () => gone, look: () => asking.now() };
  const alert = () => el("p", { className: "problem long", role: "alert" });
  const trouble = el("p", { className: "message", role: "alert", hidden: true });

  const cacheProblem = alert();
  const caches = list("Package caches of projects", CACHES);
  const cacheRows = new Map();

  let packages = null;
  const sharedProblem = alert();
  const shared = el("p", null, "Loading…");
  const clear = deleteButton({
    text: "Clear",
    label: `Clear ${SHARED}`,
    busy: "Clearing…",
    question: () =>
      `Clear ${SHARED}, ${large(packages.size)}? Builds that run go on, and it is cleared once ` +
      "none uses it. New builds wait up to a minute for it meanwhile, and then run without it. " +
      "After that, packages are downloaded again.",
    sure: "Clear it",
    path: "/storage/packages",
    what: SHARED,
    done: "cleared",
    problem: sharedProblem,
    view,
  });
  clear.hidden = true;

  const imageProblem = alert();
  const images = list("Images", IMAGES);
  images.content[1].classList.add("images");
  const imageRows = new Map();
  const unknown = el("p", { className: "problem long", hidden: true });
  const another = el(
    "p",
    { className: "message", hidden: true },
    "Another LocalMason server is on this machine. No image can be deleted, as neither server " +
      "knows the projects of the other.",
  );

  function show(now) {
    const focused = document.activeElement;
    const place = focused.closest("section");

    const known = now.caches.map((cache) => ({ ...cache, id: cache.project }));
    const ofCaches = rowsOf(cacheRows, known, (cache) => cacheRow(cache, cacheProblem, view));
    caches.show([...ofCaches.values()], "No project has a package cache.");

    packages = now.packages;
    clear.hidden = !packages || packages.clearing;
    setText(
      shared,
      packages
        ? `${sizeOf(packages.size)} of at most ${size(packages.limit)}` +
            (packages.clearing ? `. It ${CLEARING}.` : "")
        : "It is switched off.",
    );

    // By its names as well, as a newer image can take them.
    const found = new Map(now.images.map((image) => [`${image.id} ${image.names}`, image]));
    const keyed = [...found].map(([id, image]) => ({ image, id, kept: image.kept }));
    const ofImages = rowsOf(imageRows, keyed, ({ image }) => imageRow(image, imageProblem, view));
    images.show(
      [...ofImages.values()],
      now.images_error ? "" : "There are no images of LocalMason.",
    );
    setText(unknown, `The images are not known: ${oneLine(now.images_error ?? "")}`);
    unknown.hidden = !now.images_error;
    another.hidden = !now.other_server;

    if (!focused.isConnected || focused.closest("[hidden]")) {
      (place?.querySelector("h2") ?? heading).focus({ preventScroll: true });
    }
  }

  async function news() {
    const now = await send("GET", "/storage");
    if (gone) {
      return null;
    }
    show(now);
    const all = [...now.caches, now.packages].filter(Boolean);
    return all.some((cache) => cache.clearing || cache.size === null) ? BUSY : IDLE;
  }

  main.replaceChildren(
    heading,
    trouble,
    section(
      "Package caches of projects",
      "What the builds of a project have downloaded, and keep for the next one. The server " +
        "clears a cache by itself only if no build has used it for a long time.",
      cacheProblem,
      caches.content,
    ),
    section(
      "Shared package cache",
      "What builds of all projects download from PyPI, npm and crates.io, each package once.",
      sharedProblem,
      el("div", { className: "who" }, shared, clear),
    ),
    section(
      "Images",
      "The images of LocalMason itself and those for builds that were made with it. They share " +
        "parts, so deleting one can free less than its size. Nothing else of Docker is touched: " +
        "no other image, no volume and no build cache.",
      another,
      el(
        "div",
        { className: "message" },
        el("p", null, "Before you delete an image, think of what the server cannot know:"),
        el(
          "ul",
          null,
          el(
            "li",
            null,
            "One that was just built counts as not needed until a project in the configuration " +
              "names it and the server was restarted.",
          ),
          el("li", null, "An older configuration, to which you may go back, can name one too."),
          el(
            "li",
            null,
            "One without a name can be your own: what was built FROM an image of LocalMason " +
              "counts as LocalMason's.",
          ),
        ),
      ),
      el(
        "p",
        null,
        "Unraid's Docker page lists the images of projects as orphan images, as no container " +
          "uses them between builds. They have to stay, so do not remove them there.",
      ),
      imageProblem,
      unknown,
      images.content,
    ),
  );
  const asking = repeat(news, (message) => {
    setText(trouble, message);
    trouble.hidden = !message;
  });
  return () => {
    gone = true;
    asking.stop();
  };
}
