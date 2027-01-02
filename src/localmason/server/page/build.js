// One build: what it is, what has become of it, and its log.

import { call, look, repeat } from "./api.js";
import {
  age,
  clean,
  day,
  el,
  exactly,
  oneAtATime,
  oneLine,
  setText,
  setTime,
  size,
} from "./dom.js";
import {
  badge,
  cancelButton,
  details,
  isCollecting,
  isOver,
  sentBy,
  stepOf,
  took,
} from "./builds.js";
import { join } from "./newbuild.js";

const PAUSE = 2000; // milliseconds between two looks
const START = 256 * 1024; // bytes of the end of the log that are shown at first
const BLOCK = 64 * 1024; // characters in one element, as a new text lays out all of its element
const LINE = 4 * BLOCK; // characters after which a line without an end is broken all the same
const KEPT = 3_000_000; // characters in the page, before the oldest go
const SEQUENCE_LIMIT = 4096; // characters: anything longer is not a control sequence

// The end of a text that may be the beginning of a control code, or of a line break.
const UNFINISHED =
  /(?:(?:\x1b\[|\x9b)[0-?]*[ -/]*|\x1b[\]PX^_][^\x07\x1b\n]*\x1b?|\x1b[ -/]*|\r)$/;

// Removes the control codes from a text that comes in parts, however it is split.
function cleaner() {
  let held = "";
  return {
    feed(part) {
      const text = held + part;
      const from = Math.max(0, text.length - SEQUENCE_LIMIT);
      const end = UNFINISHED.exec(text.slice(from));
      held = end ? end[0] : "";
      return clean(text.slice(0, text.length - held.length));
    },
    end() {
      const text = held;
      held = "";
      return clean(text);
    },
  };
}

// The box with the output. It stays at its end if it is there.
function output() {
  const element = el("div", {
    className: "log",
    role: "region",
    "aria-label": "Log",
    tabIndex: 0, // so that the keyboard can scroll it
  });
  let size = 0;

  function add(text) {
    let last = element.lastChild?.firstChild;
    if (last?.length >= BLOCK && last.data.endsWith("\n")) {
      last.deleteData(last.length - 1, 1); // between two elements there is a line break anyway
      last = null;
    }
    if (!last || last.length >= LINE) {
      last = document.createTextNode("");
      element.append(el("div", null, last));
    }
    last.appendData(text);
    size += text.length;
  }

  return {
    element,
    // Add text, and return whether older text had to go for it.
    add(text) {
      if (!text) {
        return false;
      }
      const atEnd = element.scrollHeight - element.scrollTop - element.clientHeight < 5;
      for (let at = 0; at < text.length; ) {
        const line = text.indexOf("\n", at + BLOCK);
        let end = Math.min(line < 0 ? text.length : line + 1, at + LINE);
        if (end < text.length && /[\ud800-\udbff]/.test(text[end - 1])) {
          end -= 1; // or it would cut a character in two
        }
        add(text.slice(at, end));
        at = end;
      }
      let dropped = false;
      while (size > KEPT && element.childElementCount > 1) {
        size -= element.firstChild.textContent.length;
        element.firstChild.remove();
        dropped = true;
      }
      if (atEnd) {
        element.scrollTop = element.scrollHeight;
      }
      return dropped;
    },
    isEmpty: () => size === 0,
    clear() {
      element.replaceChildren();
      size = 0;
    },
  };
}

// Save a text that was put together here as a file.
function save(name, parts) {
  const address = URL.createObjectURL(new Blob(parts, { type: "text/plain;charset=utf-8" }));
  el("a", { href: address, download: name }).click();
  setTimeout(() => URL.revokeObjectURL(address), 60_000);
}

function sourceOf(build) {
  if (build.source_kind === "github") {
    return `${build.repo}, commit ${build.commit}`;
  }
  return `uploaded files, ${build.dirty ? "with uncommitted changes" : "as committed"}`;
}

// The files that a build is to keep, and what has become of them.
function filesPart(build, isGone) {
  const text = el("p");
  const problem = el("p", { className: "problem long", role: "alert" });
  const download = el(
    "button",
    {
      type: "button",
      className: "quiet",
      hidden: true,
      onclick: oneAtATime(async () => {
        setText(problem, "");
        try {
          const { path } = await call("POST", `/builds/${build.id}/artifacts/link`);
          if (!isGone()) {
            // As a download, so that the page also stays if the server answers with an error.
            el("a", { href: path, download: "" }).click();
          }
        } catch (error) {
          setText(problem, `The files could not be downloaded: ${oneLine(error.message)}`);
          if (error.status === undefined) {
            throw error;
          }
        }
      }),
    },
    "Download the files",
  );
  const wanted = build.artifacts_requested.map((path) => el("li", null, oneLine(path)));
  const element = el(
    "div",
    { role: "region", "aria-label": "Files" },
    el("div", { className: "who log-head" }, el("h2", { tabIndex: -1 }, "Files"), download),
    problem,
    el("ul", { className: "arguments", "aria-label": "Files that were asked for" }, wanted),
    text,
  );

  function describe(now) {
    if (now.artifacts) {
      const { files, size: bytes, skipped, expires_at: end } = now.artifacts;
      const until = day(end);
      until.title = exactly(end);
      const left =
        skipped === 1
          ? " 1 link or special file was left out."
          : ` ${skipped} links or special files were left out.`;
      return [
        `${files} ${files === 1 ? "file" : "files"}, ${size(bytes)}, kept until `,
        until,
        ".",
        skipped ? left : "",
      ];
    }
    if (now.artifacts_reason) {
      return [`There are no files: ${oneLine(now.artifacts_reason)}`];
    }
    return [
      isCollecting(now)
        ? "The server is collecting them."
        : "If the build passes, the server keeps them for a while.",
    ];
  }

  let shown = null;
  return {
    element,
    set(now) {
      download.hidden = !now.artifacts;
      const content = describe(now);
      const words = content.map((part) => part.textContent ?? part).join("");
      if (words !== shown) { // or a selection in it would be lost
        shown = words;
        text.replaceChildren(...content);
      }
    },
  };
}

// The view.
export function build(main, session, id) {
  let gone = false;
  const trouble = el("p", { className: "message", role: "alert", hidden: true });
  const place = el("div", null, el("p", null, "Loading…"));
  let shown = null; // what show() changes, once the build is there

  function first(build) {
    const facts = el("dl", { className: "facts" });
    const fact = (name, ...content) => {
      const value = el("dd", { className: "long" }, content);
      const row = el("div", null, el("dt", null, name), value);
      facts.append(row);
      return { row, value };
    };
    const state = badge();
    const more = el("span", { className: "long" });
    fact("State", state.element, " ", more);
    fact("Project", build.project);
    fact("Command", el("code", null, clean(join(build.command))));
    fact("Source", sourceOf(build));
    const sent = el("time");
    fact("Sent", sent, ` by ${sentBy(build)}`);
    const time = el("time");
    const ran = fact("Took", time);
    const step = fact("Step");

    const cancel = cancelButton(build, () => gone, () => asking.now());
    const again =
      build.source_kind === "github" &&
      el("a", { className: "button", href: `#/new/${build.id}` }, "Start again");
    const download = el(
      "button",
      { type: "button", className: "quiet", onclick: () => saveAll(download, problem) },
      "Download whole log",
    );
    const problem = el("p", { className: "problem", role: "alert" });
    const files = build.artifacts_requested.length ? filesPart(build, () => gone) : null;
    const note = el("p", { className: "hint", hidden: true }, "Older output is left out here: ");
    note.append("the whole log has all of it.");
    const cut = el("p", { className: "hint", hidden: true }, "The log was cut at its size limit.");
    const none = el("p", { hidden: true });
    const log = output();
    place.replaceChildren(
      facts,
      el("div", { className: "buttons" }, cancel, again),
      ...(files ? [files.element] : []),
      el("div", { className: "who log-head" }, el("h2", { tabIndex: -1 }, "Log"), download),
      problem,
      note,
      cut,
      none,
      log.element,
    );

    return {
      log,
      note,
      set(now) {
        const over = isOver(now);
        state.set(now);
        setText(more, details(now));
        setTime(sent, now.created_at, `${age(now.created_at)} ago`);
        ran.row.hidden = !now.started_at;
        ran.row.firstChild.textContent = over ? "Took" : "Runs for";
        if (now.started_at) {
          setTime(time, now.started_at, over ? took(now) : age(now.started_at));
        }
        step.row.hidden = !now.step;
        setText(step.value, now.step ? stepOf(now) : "");
        if (over && cancel.isConnected) {
          const focused = cancel === document.activeElement;
          cancel.remove();
          if (focused) {
            place.querySelector("h2").focus({ preventScroll: true });
          }
        }
        if (again) {
          again.hidden = !over;
        }
        cut.hidden = !now.log_cut;
        files?.set(now);
      },
      empty(over) {
        const isEmpty = log.isEmpty();
        setText(none, over ? "It has no output." : "There is no output yet.");
        none.hidden = !isEmpty;
        log.element.hidden = isEmpty;
      },
    };
  }

  let offset = null; // of the next output, in bytes
  let codes = cleaner();
  let stored = 0; // how long the log was at the last look, which may lag behind
  let partial = false; // whether what comes next begins in the middle of a line

  async function readLog(now) {
    // After a restart the server may fetch the source again, and begin the log anew.
    // The size at the end is exact, and then shows it also if the stored one lagged behind.
    const anew = now.log_size < stored || (isOver(now) && now.log_size < offset);
    stored = now.log_size;
    // At first, and if the tab was hidden while very much came.
    if (offset === null || anew || now.log_size - offset > KEPT) {
      offset = Math.max(0, now.log_size - START - 1); // one more, which may be a line break
      partial = offset > 0;
      codes = cleaner();
      shown.log.clear();
      shown.note.hidden = !partial;
    }
    for (;;) {
      const part = await look(`/builds/${id}/logs?offset=${offset}`);
      if (gone) {
        return true;
      }
      offset = part.next_offset;
      let text = part.text;
      if (partial && text) {
        text = text.slice(text.indexOf("\n") + 1) || text; // there may be only one very long line
        partial = false;
      }
      // Seen before it is added to, as what is hidden cannot be scrolled.
      shown.log.element.hidden = false;
      const dropped = shown.log.add(codes.feed(text) + (part.complete ? codes.end() : ""));
      shown.note.hidden &&= !dropped;
      if (part.complete || !part.text || (!isOver(now) && offset >= now.log_size)) {
        return part.complete;
      }
    }
  }

  async function news() {
    let now;
    try {
      now = await look(`/builds/${id}`);
    } catch (error) {
      if (error.status !== 404 || gone) {
        throw error;
      }
      place.replaceChildren(
        el("p", null, error.message),
        el("p", null, el("a", { href: "#/" }, "Show all builds")),
      );
      return null;
    }
    if (gone) {
      return null;
    }
    shown ??= first(now);
    shown.set(now);
    const complete = await readLog(now);
    if (gone) {
      return null;
    }
    shown.empty(isOver(now));
    if (complete && !isOver(now)) {
      return 0; // it ended just now
    }
    return complete ? null : PAUSE;
  }

  // The log as the server has it, with its codes. It can have 200 MB, so it goes into blobs.
  async function saveAll(button, problem) {
    if (button.getAttribute("aria-disabled") === "true") {
      return;
    }
    button.setAttribute("aria-disabled", "true");
    setText(problem, "");
    const text = button.textContent;
    const parts = [];
    try {
      const { log_size: size } = await call("GET", `/builds/${id}`);
      for (let at = 0; !gone; ) {
        const part = await call("GET", `/builds/${id}/logs?offset=${at}`);
        parts.push(new Blob([part.text]));
        at = part.next_offset;
        if (part.complete || !part.text || at >= size) {
          break;
        }
        setText(button, `Downloading, ${Math.floor((100 * at) / size)}%`);
      }
      if (!gone) {
        save(`localmason-build-${id}.txt`, parts);
      }
    } catch (error) {
      setText(problem, `The log could not be downloaded: ${error.message}`);
      if (error.status === undefined) {
        throw error;
      }
    } finally {
      setText(button, text);
      button.setAttribute("aria-disabled", "false");
    }
  }

  main.replaceChildren(el("h1", null, `Build ${id}`), trouble, place);
  const asking = repeat(news, (message) => {
    setText(trouble, message);
    trouble.hidden = !message;
  });
  return () => {
    gone = true;
    asking.stop();
  };
}
