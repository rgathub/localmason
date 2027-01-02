// The list of builds: what runs, what waits and why, and what has ended.

import { call, look, repeat } from "./api.js";
import {
  age,
  arrange,
  ask,
  duration,
  el,
  field,
  newId,
  oneLine,
  say,
  setText,
  setTime,
  table,
  tableRow,
} from "./dom.js";
import { forPage, join } from "./newbuild.js";

const BUSY = 2000; // milliseconds between two looks while something runs or waits
const IDLE = 10_000;
const FEW = 50; // builds that have ended
const MANY = 200;
const COMMAND_WIDTH = 200; // characters of a command in the list
const GB = 1024 ** 3;

const GOING = ["Build", "Project", "Command", "State", "Sent by", "Actions"];
const ENDED = ["Build", "Project", "Command", "Result", "Took", "Ended", "Sent by"];
const RESULTS = ["passed", "failed", "timed_out", "cancelled", "error"];

const word = (state) => state.replace("_", " ");

// Whether a build has its final state.
export const isOver = (build) => RESULTS.includes(build.state);

// Whether the command of a build has passed, and the server is packing the files to keep.
export const isCollecting = (build) =>
  build.state === "running" && build.exit_code === 0 && Boolean(build.progress_message);

// The state of a build as a word with a colour. set(build) changes it.
export function badge() {
  const element = el("span", { className: "state" });
  return {
    element,
    set(build) {
      element.dataset.state = build.state;
      setText(element, word(build.state));
    },
  };
}

// "the command", or "setup command 2".
export function stepOf(build) {
  return build.step === "command" ? "the command" : build.step.replace("setup", "setup command");
}

// Why a build has its state, or what it does, in a few words.
export function details(build) {
  const code = build.exit_code === null ? "" : `exit code ${build.exit_code}`;
  const reason = oneLine(forPage(build.reason ?? ""));
  const progress =
    build.progress === null ? "" : oneLine(`${build.progress}% ${build.progress_message ?? ""}`);
  const parts = {
    queued: [build.waiting_reason || `place ${build.position}`],
    preparing: [build.step && stepOf(build), progress],
    running: [isCollecting(build) ? build.progress_message : progress],
    passed: [],
    failed: [code, reason],
    timed_out: ["it reached the time limit of its project"],
    cancelled: [reason],
    error: [`no result of the command: ${reason || "the server gave no reason"}`],
  }[build.state];
  return parts.filter(Boolean).join(", ");
}

// How long a build ran, or "" if it never did.
export function took(build) {
  return build.started_at && build.finished_at
    ? duration((new Date(build.finished_at) - new Date(build.started_at)) / 1000)
    : "";
}

// Who sent a build, and with which key.
export function sentBy(build) {
  return [build.user, build.from_page ? "on the page" : build.client]
    .filter(Boolean)
    .join(", ");
}

// A button that cancels a build, after a question. isGone tells whether the view has gone, and
// then() is called once there may be news.
export function cancelButton(build, isGone, then) {
  const button = el(
    "button",
    { type: "button", className: "quiet", "aria-label": `Cancel build ${build.id}` },
    "Cancel",
  );
  button.addEventListener("click", async () => {
    if (button.getAttribute("aria-disabled") === "true") {
      return;
    }
    const heading = button.closest("[role=region], main").querySelector("h2");
    const sure = await ask(`Cancel build ${build.id} of ${build.project}?`, "Cancel the build");
    if (!button.isConnected) {
      heading.focus({ preventScroll: true }); // the build has ended meanwhile
    }
    if (!sure) {
      return;
    }
    button.setAttribute("aria-disabled", "true"); // one that runs takes a moment to stop
    let message = "";
    try {
      const now = await call("POST", `/builds/${build.id}/cancel`);
      if (isCollecting(now)) {
        message = `Build ${build.id} has passed, and only its files are not kept.`;
      } else {
        message = `Build ${build.id} is ${isOver(now) ? "cancelled" : "stopping"}.`;
      }
    } catch (error) {
      button.setAttribute("aria-disabled", "false");
      if (error.status === undefined) {
        throw error;
      }
      message = error.message;
      if (error.status === 0) {
        message += ` It may be cancelled all the same: look at build ${build.id} again shortly.`;
      }
    }
    if (!isGone()) {
      say(message);
      then();
    }
  });
  return button;
}

function link(build) {
  return el(
    "a",
    { href: `#/builds/${build.id}`, "aria-label": `Build ${build.id}` },
    `#${build.id}`,
  );
}

function commandOf(build) {
  const text = oneLine(join(build.command));
  return el(
    "code",
    { className: "long" },
    text.length > COMMAND_WIDTH ? `${text.slice(0, COMMAND_WIDTH)}…` : text,
  );
}

// The row of a build that runs or waits: {row, set}. It stays the same one when the build starts.
function goingRow(build, isGone, then, moveFirst) {
  const state = badge();
  const more = el("span", { className: "long" });
  const time = el("time");
  let isFirst = false;
  let moving = false;
  const showFirst = () => first.setAttribute("aria-disabled", String(moving || isFirst));
  const first = el(
    "button",
    {
      type: "button",
      className: "quiet",
      "aria-label": `Move build ${build.id} to the front`,
      onclick: async () => {
        if (moving || isFirst) {
          return;
        }
        moving = true;
        showFirst();
        try {
          await moveFirst(build);
        } finally {
          moving = false;
          showFirst();
        }
      },
    },
    "Move to front",
  );
  const row = tableRow(GOING, [
    link(build),
    el("span", { className: "long" }, build.project),
    commandOf(build),
    [state.element, " ", more, " ", time],
    el("span", { className: "long" }, sentBy(build)),
    el("span", { className: "actions" }, first, cancelButton(build, isGone, then)),
  ]);
  return {
    row,
    set(now, isAdmin) {
      const queued = now.state === "queued";
      state.set(now);
      setText(more, details(now));
      const from = now.started_at ?? now.created_at;
      setTime(time, from, more.textContent ? `· ${age(from)}` : age(from));
      first.hidden = !(isAdmin && queued);
      isFirst = now.position === 1;
      showFirst();
    },
  };
}

function endedRow(build) {
  const state = badge();
  const files = el("span", { className: "hint" }, "has files");
  const time = el("time");
  state.set(build);
  return {
    row: tableRow(ENDED, [
      link(build),
      el("span", { className: "long" }, build.project),
      commandOf(build),
      [state.element, " ", files, el("span", { className: "long brief" }, details(build))],
      took(build) || "did not run",
      time,
      el("span", { className: "long" }, sentBy(build)),
    ]),
    set(now) {
      files.hidden = !now.artifacts; // they go after some days
      setTime(time, build.finished_at, `${age(build.finished_at)} ago`);
    },
  };
}

// A part of the page with a table of builds, or a text in its place.
function list(title, columns, ...above) {
  const id = newId();
  const heading = el("h2", { id, tabIndex: -1 }, title);
  const builds = table(title, columns, []);
  const none = el("p", null, "Loading…");
  builds.hidden = true;
  return {
    heading,
    element: el(
      "div",
      { className: "list", role: "region", "aria-labelledby": id },
      heading,
      above,
      none,
      builds,
    ),
    // empty is the text for no rows.
    show(rows, empty) {
      setText(none, empty);
      // Seen first, as what is hidden cannot keep the focus.
      builds.hidden = !rows.length;
      none.hidden = rows.length > 0;
      arrange(builds.tBodies[0], rows);
    },
  };
}

// The rows of some builds, in their order. Those that were there already are kept, by number. Also
// for other things with an id.
export function rowsOf(known, builds, make, ...values) {
  const left = new Map(builds.map((build) => [build.id, known.get(build.id) ?? make(build)]));
  known.clear();
  for (const build of builds) {
    const kept = left.get(build.id);
    kept.set(build, ...values);
    known.set(build.id, kept);
  }
  return new Map([...left].map(([id, { row }]) => [id, row]));
}

// The view. refresh asks again who is signed in, and shows what they may see.
export function builds(main, session, { refresh }) {
  const isAdmin = session.role === "admin";
  const going = new Map();
  const ended = new Map();
  let gone = false;
  let limit = FEW;
  let filled = false; // whether the filters have their choices

  const title = el("h1", { tabIndex: -1 }, "Builds");
  const trouble = el("p", { className: "message", role: "alert", hidden: true });
  const usage = el("p", { className: "usage" });
  const pausedText = el("span");
  const pausedTime = el("time");
  const pausedRest = el("span");
  const paused = el(
    "p",
    { className: "message", hidden: true },
    pausedText,
    pausedTime,
    pausedRest,
  );
  const pause = el("button", { type: "button", className: "quiet", hidden: true });
  const server = el("div", { className: "who", hidden: true }, usage, pause);
  let isPaused = false;

  const all = ["", "(all)"]; // which no project or user can be called
  const filter = (label, choices) =>
    field(label, { onchange: poll }, { tag: "select", choices: [all, ...choices] });
  const project = filter("Project", []);
  const result = filter("Result", RESULTS.map((state) => [state, word(state)]));
  const user = filter("User", []);

  const running = list("Running", GOING);
  const queue = list("Queue", GOING);
  const recent = list(
    "Recent",
    ENDED,
    el("div", { className: "filters" }, project.row, result.row, isAdmin && user.row),
  );
  const more = el(
    "button",
    {
      type: "button",
      className: "quiet",
      hidden: true,
      onclick: () => {
        limit = MANY;
        recent.heading.focus({ preventScroll: true }); // as the button goes
        poll();
      },
    },
    "Show more",
  );
  const last = el("p", { className: "hint", hidden: true }, `These are the last ${MANY}.`);
  recent.element.append(more, last);

  function query() {
    const wanted = new URLSearchParams({ finished: "true", limit });
    for (const [name, { input }] of Object.entries({ project, state: result, user })) {
      if (input.value) {
        wanted.set(name, input.value);
      }
    }
    return `/builds?${wanted}`;
  }

  // Who is no longer an admin still has the list, and news() sees to the rest.
  function notAllowed(error) {
    if (error.status !== 403) {
      throw error;
    }
    return [];
  }

  async function fill() {
    const [projects, users] = await Promise.all([
      look("/projects"),
      isAdmin ? look("/users").catch(notAllowed) : [],
    ]);
    if (!gone && !filled) {
      filled = true;
      for (const [{ input }, found] of [[project, projects], [user, users]]) {
        input.append(...found.map(({ name }) => el("option", { value: name }, name)));
      }
    }
  }

  function showQueue(now) {
    const admin = now.server; // null for everybody else
    isPaused = now.paused;
    server.hidden = !admin;
    pause.hidden = !admin;
    setText(pause, now.paused ? "Resume queue" : "Pause queue");
    paused.hidden = !now.paused;
    if (now.paused && admin?.paused_since) {
      setText(pausedText, `${admin.paused_by} paused the queue `);
      setTime(pausedTime, admin.paused_since, `${age(admin.paused_since)} ago`);
      setText(pausedRest, ". Builds that run go on, and no others start.");
    } else {
      setText(pausedText, "The queue is paused. Builds that run go on, and no others start.");
      setText(pausedTime, "");
      setText(pausedRest, "");
    }
    if (admin) {
      const number = (value) => String(Math.round(value * 10) / 10);
      const disk = admin.free_disk === null ? null : admin.free_disk / GB;
      setText(
        usage,
        [
          `${number(admin.cpus)} of ${number(admin.all_cpus)} CPUs`,
          `${number(admin.memory / GB)} of ${number(admin.all_memory / GB)} GB memory`,
          disk === null
            ? "free disk space unknown"
            : `${disk < 1024 ? `${Math.floor(disk)} GB` : `${number(disk / 1024)} TB`} free`,
        ].join(" · "),
      );
    }
  }

  function show(now, over, asked) {
    const focused = document.activeElement;
    const section = [running, queue, recent].find(({ element }) => element.contains(focused));
    showQueue(now);
    // The list of those that have ended was asked for later, so it is right about them.
    const ids = new Set(over.map(({ id }) => id));
    const still = (build) => !ids.has(build.id);
    const [runs, waits] = [now.running.filter(still), now.queued.filter(still)];
    const rows = rowsOf(
      going,
      [...runs, ...waits],
      (build) => goingRow(build, () => gone, poll, moveFirst),
      Boolean(now.server),
    );
    running.show(runs.map(({ id }) => rows.get(id)), "Nothing runs.");
    queue.show(waits.map(({ id }) => rows.get(id)), "Nothing waits.");
    if (asked === query()) { // else the next answer is the right one
      const filtered = [project, result, user].some(({ input }) => input.value);
      recent.show(
        [...rowsOf(ended, over, endedRow).values()],
        filtered ? "No build fits this choice." : "No build has ended yet.",
      );
      more.hidden = limit === MANY || over.length < limit;
      last.hidden = limit !== MANY || over.length < limit;
    }
    if (!focused.isConnected || focused.closest("[hidden]")) {
      const row = focused.isConnected && focused.closest("tr");
      const next = row && row.querySelector("button:not([hidden])");
      (next || section?.heading || title).focus({ preventScroll: true });
    }
  }

  async function news() {
    if (!filled) {
      await fill();
    }
    const now = gone ? null : await look("/queue");
    if (gone) {
      return null;
    }
    if (isAdmin && !now.server) { // another admin has made them a user
      await refresh(); // which ends this view
      return null;
    }
    const asked = query();
    const over = await look(asked);
    if (gone) {
      return null;
    }
    show(now, over, asked);
    return now.running.length || now.queued.length ? BUSY : IDLE;
  }

  // Changes the queue, and looks at once what has become of it.
  async function change(path, done = "") {
    let message = done;
    try {
      await call("POST", path);
    } catch (error) {
      if (error.status === undefined) {
        throw error;
      }
      message = error.message;
      if (error.status === 0) {
        message += " It may have been done all the same.";
      }
    }
    if (!gone) {
      if (message) {
        say(message);
      }
      poll();
    }
  }

  function moveFirst(build) {
    return change(`/builds/${build.id}/first`, `Build ${build.id} is the next one to start.`);
  }

  let changing = false;
  pause.addEventListener("click", async () => {
    if (!changing) {
      changing = true;
      await change(isPaused ? "/queue/resume" : "/queue/pause");
      changing = false;
    }
  });

  main.replaceChildren(
    el(
      "div",
      { className: "who" },
      title,
      el("a", { className: "button", href: "#/new" }, "New build"),
    ),
    trouble,
    server,
    paused,
    running.element,
    queue.element,
    recent.element,
  );
  const asking = repeat(news, (message) => {
    setText(trouble, message);
    trouble.hidden = !message;
  });

  function poll() {
    asking.now();
  }

  return () => {
    gone = true;
    asking.stop();
  };
}
