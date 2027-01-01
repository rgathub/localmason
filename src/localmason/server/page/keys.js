// The keys of an account, one's own or another's: the list, a new one, and revoking.

import { call } from "./api.js";
import {
  ask,
  day,
  el,
  field,
  form,
  oneAtATime,
  refill,
  say,
  secret,
  section,
  show,
  table,
  tableRow,
} from "./dom.js";

const COLUMNS = ["Name", "Made", "Last used", "Actions"];

// Show a new key, which cannot be seen again, with how to set up a computer with it.
function showKey({ name, key }) {
  const set = (variable, value) =>
    `[Environment]::SetEnvironmentVariable("${variable}", "${value}", "User")`;
  return show(
    `The key ${name}`,
    el("p", null, "Copy it now: it is not shown again."),
    secret("Key", key),
    el("p", null, "To use it on a Windows computer, run these two lines there in PowerShell:"),
    secret(
      "PowerShell lines",
      `${set("LOCALMASON_URL", location.origin)}\n${set("LOCALMASON_KEY", key)}`,
    ),
    el(
      "p",
      null,
      "Then start again the programs that are to use it, such as the terminal. On Linux and " +
        "macOS, set the same two names in your shell's profile.",
    ),
    location.protocol === "https:" &&
      el(
        "p",
        null,
        "If you made the certificate of this page yourself, the command does not accept it. Then " +
          "LOCALMASON_URL has to be the http address of the server.",
      ),
  );
}

// The part of a view for the keys at this path of the API. Title names the table, and none says
// that there are no keys. send is call(), or what a view has in its place. more(key, done) gives
// further buttons for a key, and is to call done(message) once the key has changed.
//
// An answer may come when the same person has gone to another view. Then keys is no longer in the
// page, and nothing may show. After the sign-in has ended, call() sees to that.
export function keysSection({ path, about, title, none, send = call, more = () => null }) {
  const list = el("div", null, el("p", null, "Loading…"));
  let asked = 0; // how often, as only the last answer counts

  async function load() {
    asked += 1;
    const number = asked;
    let content;
    let again = null;
    try {
      const found = await send("GET", path);
      content = [found.length ? table(title, COLUMNS, found.map(row)) : el("p", null, none)];
    } catch (error) {
      again = el(
        "button",
        { type: "button", className: "quiet", onclick: load },
        "Load the keys again",
      );
      content = [el("p", { className: "problem" }, error.message), again];
    }
    if (number === asked) {
      refill(list, content, again);
    }
  }

  function row(key) {
    const revoke = el(
      "button",
      {
        type: "button",
        className: "quiet",
        "aria-label": `Revoke ${key.name}`,
        onclick: oneAtATime(() => remove(key)),
      },
      "Revoke",
    );
    return tableRow(COLUMNS, [
      el("span", { className: "long" }, key.name),
      day(key.created_at),
      key.last_used ? day(key.last_used) : "never",
      [more(key, done), revoke],
    ]);
  }

  async function remove(key) {
    const question = `Revoke the key ${key.name}? What uses it can no longer reach the server.`;
    if (!(await ask(question, "Revoke"))) {
      return;
    }
    let message = `The key ${key.name} is revoked.`;
    try {
      await send("DELETE", `${path}/${key.id}`);
    } catch (error) {
      if (error.status === 401) {
        return; // the sign-in form is there already
      }
      message = error.message;
      if (error.status === 0) {
        message += " The key may have been revoked all the same.";
      }
    }
    await done(message);
  }

  async function done(message) {
    if (!keys.isConnected) {
      return;
    }
    say(message);
    await load();
    keys.querySelector("h2").focus(); // as the button is gone
  }

  const name = field(
    "Name of the new key",
    { autocapitalize: "none", spellcheck: false, autocomplete: "off" },
    {
      hint: "Such as the name of the computer that will use it.",
      check: (value) => (value.trim() ? "" : "Give the key a name."),
    },
  );
  const keys = section(
    "Keys",
    about,
    list,
    form([name], "Make the key", async () => {
      let made;
      try {
        made = await send("POST", path, { name: name.input.value.trim() });
      } catch (error) {
        if (error.status === 0 && keys.isConnected) {
          load();
          error.message +=
            " The key may have been made all the same. Then it is in the list: revoke it there, " +
            "as nobody has seen it.";
        }
        throw error;
      }
      if (!keys.isConnected) {
        return;
      }
      name.input.value = "";
      load();
      await showKey(made);
    }),
  );
  load();
  return keys;
}
