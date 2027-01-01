// Starting a build from GitHub, and asking whether its files have passed already.

import { call } from "./api.js";
import { age, el, field, form, newId, secret } from "./dom.js";

// The arguments of a command, as a list. Blanks separate them. Single and double quotes keep
// blanks; in double quotes \" and \\ stand for " and \, and any other backslash is itself. Throws
// an Error if a quote is open.
export function split(text) {
  const found = [];
  let argument = null; // null between two of them
  let quote = "";
  for (let i = 0; i < text.length; i += 1) {
    const character = text[i];
    if (quote) {
      if (character === quote) {
        quote = "";
      } else if (quote === '"' && character === "\\" && '"\\'.includes(text[i + 1] ?? " ")) {
        i += 1;
        argument += text[i];
      } else {
        argument += character;
      }
    } else if (character === '"' || character === "'") {
      quote = character;
      argument ??= "";
    } else if (/\s/.test(character)) {
      if (argument !== null) {
        found.push(argument);
        argument = null;
      }
    } else {
      argument = (argument ?? "") + character;
    }
  }
  if (quote) {
    throw new Error(`There is a quote ${quote} without its second one.`);
  }
  return argument === null ? found : [...found, argument];
}

// A command as text, from which split() makes the same list.
export function join(command) {
  return command
    .map((argument) => {
      if (/^[^\s"']+$/.test(argument)) {
        return argument;
      }
      return argument.includes("'")
        ? `"${argument.replace(/["\\]/g, "\\$&")}"`
        : `'${argument}'`;
    })
    .join(" ");
}

// A text of the server as it is true here: the client can send files, and the page cannot.
export function forPage(text) {
  return text.replace("push it first, or use --files", "push it first");
}

// What to say of a request that failed.
function explain(error) {
  const text = forPage(error.message);
  return error.status === 503 && !/try again/i.test(text) ? `${text}: try again shortly` : text;
}

// A random UUID. crypto.randomUUID is only there with HTTPS.
function uuid() {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
  return hex.replace(/^(.{8})(.{4})(.{4})(.{4})(.{12})$/, "$1-$2-$3-$4-$5");
}

// The view. With the number of a build, the form is filled as that build was sent.
export function newBuild(main, session, id) {
  const place = el("div", null, el("p", null, "Loading…"));
  let gone = false;

  async function load() {
    try {
      const [projects, like] = await Promise.all([
        call("GET", "/projects"),
        id ? call("GET", `/builds/${id}`) : null,
      ]);
      if (!gone) {
        place.replaceChildren(...content(projects, like, () => gone));
      }
    } catch (error) {
      if (error.status === undefined) {
        throw error;
      }
      place.replaceChildren(
        el("p", { className: "problem", role: "alert" }, error.message),
        el("button", { type: "button", className: "quiet", onclick: load }, "Load the form again"),
      );
    }
  }

  main.replaceChildren(el("h1", null, "New build"), place);
  load();
  return () => {
    gone = true;
  };
}

function content(projects, like, isGone) {
  if (!projects.length) {
    return [el("p", null, "There is no project yet that you may use. An admin can change that.")];
  }

  const project = field(
    "Project",
    {},
    {
      tag: "select",
      choices: [
        ...(projects.length > 1 ? [["", "Choose a project"]] : []),
        ...projects.map(({ name }) => [name, name]),
      ],
      check: (value) => (value ? "" : "Choose a project."),
    },
  );
  const ref = field(
    "Branch, tag or commit",
    { autocapitalize: "none", autocomplete: "off" },
    {
      hint: "It has to be on GitHub.",
      check: (value) => (value.trim() ? "" : "Say what to build, such as main."),
    },
  );
  const command = field(
    "Command",
    { rows: 2, autocapitalize: "none", autocomplete: "off" },
    {
      tag: "textarea",
      hint: "Blanks separate its arguments. Put quotes around one that has blanks.",
      check: (value) => {
        try {
          return split(value)[0] ? "" : "Type the command.";
        } catch (error) {
          return error.message;
        }
      },
    },
  );

  for (const { input } of [ref, command]) {
    input.spellcheck = false;
  }

  const listName = newId();
  const list = el("ol", { className: "arguments", "aria-labelledby": listName });
  const preview = el("div", null, el("p", { id: listName, className: "hint" }, "Arguments"), list);
  const answer = el("p", { className: "answer", role: "status" });
  const local = el("div", { className: "local" });
  const ask = el("button", { type: "button", className: "quiet", onclick: check }, "Has it passed?");

  const chosen = () => projects.find(({ name }) => name === project.input.value);
  const isLocal = () => chosen()?.github === null;

  // Kept until an answer comes: pressed once more, the server knows that it is the same build.
  let last = { id: null, what: null };

  async function start() {
    if (isLocal()) {
      return;
    }
    const wanted = {
      project: chosen().name,
      command: split(command.input.value),
      source: { kind: "github", repo: chosen().github, ref: ref.input.value.trim() },
    };
    const what = JSON.stringify(wanted);
    if (last.what !== what) {
      last = { id: uuid(), what };
    }
    try {
      const build = await call("POST", "/builds", { request_id: last.id, ...wanted });
      if (!isGone()) {
        location.hash = `#/builds/${build.id}`;
      }
    } catch (error) {
      error.message =
        error.status === 0
          ? `${error.message} The build may have been started. Look at the list of builds, or ` +
            "press again: that does not start it twice."
          : explain(error);
      throw error;
    }
  }

  let asked = 0; // the answer to an older question does not count

  async function check() {
    if (ask.getAttribute("aria-disabled") === "true") {
      return;
    }
    let wrong = null;
    for (const each of [project, ref, command]) {
      const message = each.check();
      each.fail(message);
      wrong ??= message ? each : null;
    }
    if (wrong) {
      wrong.input.focus();
      return;
    }
    const query = new URLSearchParams({ project: chosen().name, ref: ref.input.value.trim() });
    for (const argument of split(command.input.value)) {
      query.append("command", argument);
    }
    asked += 1;
    const question = asked;
    ask.setAttribute("aria-disabled", "true");
    answer.replaceChildren("Asking…");
    let said;
    try {
      const build = await call("GET", `/passes?${query}`);
      said = [
        "Yes, ",
        el("a", { href: `#/builds/${build.id}` }, `build ${build.id}`),
        ` passed with exactly these files and this command, ${age(build.finished_at)} ago.`,
      ];
    } catch (error) {
      if (error.status === undefined) {
        throw error;
      }
      said = [explain(error)];
    } finally {
      ask.setAttribute("aria-disabled", "false");
    }
    if (question === asked) {
      answer.replaceChildren(...said);
    }
  }

  function changed() {
    asked += 1;
    answer.replaceChildren();
    let found = [];
    try {
      found = split(command.input.value);
    } catch {
      // It is said once the form is sent: the second quote may be typed next.
    }
    preview.hidden = !found.length;
    list.replaceChildren(...found.map((argument) => el("li", null, argument)));

    for (const element of [ref.row, press, ask]) {
      element.hidden = isLocal();
    }
    local.hidden = !isLocal();
    if (isLocal()) {
      const typed = command.input.value.trim() || "COMMAND";
      const line = secret(
        "Command to copy",
        `localmason run --project ${chosen().name} --files . -- ${typed}`,
      );
      line.querySelector(".secret").autofocus = false; // it is no dialog
      local.replaceChildren(
        el(
          "p",
          null,
          `The project ${chosen().name} has no GitHub repository, so the page has no files to ` +
            "build. Send them from a computer that has them: run this in the project's folder.",
        ),
        line,
      );
    } else {
      local.replaceChildren();
    }
  }

  const shown = form([project, ref, command, preview, local], "Start the build", start);
  const press = shown.querySelector("button[type=submit]");
  press.after(" ", ask, answer);
  shown.addEventListener("input", changed);
  shown.classList.add("new");

  if (like) {
    project.input.value = projects.some(({ name }) => name === like.project) ? like.project : "";
    ref.input.value = like.commit ?? "";
    command.input.value = join(like.command);
  }
  changed();
  return [shown];
}
