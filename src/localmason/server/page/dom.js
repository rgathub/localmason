// Helpers that build what the page shows. All text becomes text nodes, never HTML.

// Make an element. A property is set as such if the element has it, else as an attribute; one that
// is null or false is left out. A function named on… listens to that event. Children are elements,
// strings, numbers or lists of them; null and false are left out.
export function el(tag, properties, ...children) {
  const element = document.createElement(tag);
  for (const [name, value] of Object.entries(properties ?? {})) {
    if (value === null || value === undefined || value === false) {
      continue;
    }
    if (name.startsWith("on")) {
      element.addEventListener(name.slice(2), value);
    } else if (name in element) {
      element[name] = value;
    } else {
      element.setAttribute(name, value);
    }
  }
  const wanted = (child) => child !== null && child !== undefined && child !== false;
  element.append(...children.flat(Infinity).filter(wanted));
  return element;
}

let names = 0;

// An id that no other element has, to connect two elements.
export function newId() {
  names += 1;
  return `id-${names}`;
}

const SHOWN = 10_000; // milliseconds
let clearing;

// Tell something that has happened, also to a screen reader. It goes after a while. What matters
// for longer belongs into the page itself. Not seen while a dialog is open.
export function say(message) {
  const place = document.getElementById("messages");
  clearTimeout(clearing);
  place.replaceChildren(el("p", null, message));
  clearing = setTimeout(() => place.replaceChildren(), SHOWN);
}

// A labelled input with a place for a hint and for what is wrong with it. Properties are those of
// the input. check gets the value, and returns what is wrong or "". Returns {row, input, fail}:
// the row to show, and fail(message) to say that it is wrong, with "" for right.
export function field(label, properties, { hint = "", check = () => "" } = {}) {
  const id = newId();
  const input = el("input", { id, type: "text", "aria-describedby": `${id}-hint`, ...properties });
  const problem = el("span", { className: "problem" });
  const row = el(
    "div",
    { className: "field" },
    el("label", { htmlFor: id }, label),
    input,
    el("p", { id: `${id}-hint`, className: "hint" }, problem, hint && el("span", null, hint)),
  );
  function fail(message) {
    problem.textContent = message;
    if (message) {
      input.setAttribute("aria-invalid", "true");
    } else {
      input.removeAttribute("aria-invalid");
    }
  }
  return { row, input, fail, check: () => check(input.value) };
}

// A form. Parts are fields from field() and other elements, in their order. Its button, or Enter,
// calls submit once all fields pass their checks, and not again until that is done. What submit
// throws is shown in the form, and if the server wants a wait, the button says for how long.
export function form(parts, button, submit) {
  const fields = parts.filter((part) => part.check);
  const problem = el("p", { className: "problem", role: "alert" });
  const press = el("button", { type: "submit" }, button);
  let busy = false;

  // Not with disabled, as the button would lose the focus.
  function setBusy(value) {
    busy = value;
    press.setAttribute("aria-disabled", String(value));
  }

  async function wait(seconds) {
    const end = performance.now() + seconds * 1000;
    for (let left = seconds; left > 0 && press.isConnected; ) {
      press.textContent = `${button} (wait ${left} s)`;
      await new Promise((done) => setTimeout(done, 200));
      left = Math.ceil((end - performance.now()) / 1000);
    }
    press.textContent = button;
    problem.textContent = ""; // it says to wait
  }

  async function send(event) {
    event.preventDefault();
    if (busy) {
      return;
    }
    problem.textContent = "";
    let wrong = null;
    for (const each of fields) {
      const message = each.check();
      each.fail(message);
      wrong ??= message ? each : null;
    }
    if (wrong) {
      wrong.input.focus();
      return;
    }
    setBusy(true);
    try {
      await submit();
    } catch (error) {
      problem.textContent = error.message;
      if (error.retryAfter) {
        await wait(error.retryAfter);
      }
      if (error.status === undefined) {
        throw error; // a mistake of the page, for the console
      }
    } finally {
      setBusy(false);
    }
  }

  return el(
    "form",
    { noValidate: true, onsubmit: send },
    parts.map((part) => part.row ?? part),
    problem,
    press,
  );
}

// One row for a table with these columns. A cell is a string, an element or a list of them.
export function tableRow(columns, cells) {
  return el(
    "tr",
    { role: "row" },
    cells.map((cell, i) => el("td", { role: "cell", "data-label": columns[i] }, cell)),
  );
}

// A table that becomes a stack of blocks on a narrow screen. Columns are their titles, of which
// "Actions" is for buttons. Rows are from tableRow(), and go into the tbody of the result. The
// roles are written out, as the stack would otherwise be no table for a screen reader.
export function table(label, columns, rows) {
  return el(
    "table",
    { role: "table", "aria-label": label },
    el(
      "thead",
      { role: "rowgroup" },
      el(
        "tr",
        { role: "row" },
        columns.map((title) => el("th", { role: "columnheader", scope: "col" }, title)),
      ),
    ),
    el("tbody", { role: "rowgroup" }, rows),
  );
}

// The event of closing comes later, and a secret should be gone at once.
function finish(dialog, result) {
  dialog.close(result);
  dialog.remove();
}

// Open a dialog and return a promise of its result: what the pressed button gives, else "".
function open(title, content, buttons) {
  const id = newId();
  return new Promise((done) => {
    const dialog = el(
      "dialog",
      {
        "aria-labelledby": id,
        onclose: () => {
          dialog.remove();
          done(dialog.returnValue);
        },
      },
      el("h2", { id }, title),
      content,
      el(
        "div",
        { className: "buttons" },
        buttons.map(([text, result, properties]) =>
          el(
            "button",
            { type: "button", onclick: () => finish(dialog, result), ...properties },
            text,
          ),
        ),
      ),
    );
    document.body.append(dialog);
    dialog.showModal();
  });
}

// Ask something that is answered with a button of this text, or with "No". True for the button.
export async function ask(question, button) {
  const answer = await open(question, null, [
    [button, "yes"],
    ["No", "", { className: "quiet", autofocus: true }],
  ]);
  return answer === "yes";
}

// Show a dialog with a "Close" button. The promise is settled once it is closed, and then nothing
// of it is left in the page.
export async function show(title, ...content) {
  await open(title, content, [["Close", ""]]);
}

// Close all dialogs, as if nothing was answered.
export function closeDialogs() {
  for (const dialog of document.querySelectorAll("dialog[open]")) {
    finish(dialog, "");
  }
}

// A text to copy, of one line or more. It cannot be changed, and is selected when it gets the
// focus. The first one of a dialog gets it at once.
export function secret(label, text) {
  const id = newId();
  const lines = text.split("\n").length;
  const box = el(lines > 1 ? "textarea" : "input", {
    id,
    className: "secret",
    readOnly: true,
    autofocus: true,
    spellcheck: false,
    value: text,
    onfocus: () => box.select(),
  });
  if (lines > 1) {
    box.rows = lines * 2; // the lines are long, and may wrap
  }
  const copy = el(
    "button",
    {
      type: "button",
      className: "quiet",
      "aria-describedby": `${id}-label`,
      onclick: () => {
        box.focus();
        box.select();
        // navigator.clipboard is only there with HTTPS.
        if (document.execCommand("copy")) {
          copy.textContent = "Copied";
          copy.focus();
        } else {
          copy.textContent = "Press Ctrl+C"; // with the text selected
        }
      },
    },
    "Copy",
  );
  return el(
    "div",
    { className: "field" },
    el("label", { htmlFor: id, id: `${id}-label` }, label),
    el("div", { className: "copied" }, box, copy),
  );
}

const DAY = { day: "numeric", month: "short", year: "numeric" };

// A day as in "1 Jan 2027", from a time or date of the API.
export function day(text) {
  // A date alone is one of UTC, and a time is shown as it is here.
  const zone = text.includes("T") ? {} : { timeZone: "UTC" };
  const shown = new Date(text).toLocaleDateString("en-GB", { ...DAY, ...zone });
  return el("time", { dateTime: text }, shown);
}

// A part of a view with a title, a text that says what it is for, and its content.
export function section(title, text, ...content) {
  return el(
    "section",
    null,
    el("div", { className: "about" }, el("h2", { tabIndex: -1 }, title), el("p", null, text)),
    el("div", null, content),
  );
}
