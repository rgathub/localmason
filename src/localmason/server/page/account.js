// The Account page: one's keys and password, and signing out.

import { call } from "./api.js";
import { ask, day, el, field, form, say, secret, show, table, tableRow } from "./dom.js";
import { notEncrypted, passwordForm } from "./signin.js";

const COLUMNS = ["Name", "Made", "Last used", "Actions"];

// Show a new key, which cannot be seen again, with how to set up a computer with it.
export function showKey({ name, key }) {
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
  );
}

function section(title, text, ...content) {
  return el(
    "section",
    null,
    el("div", { className: "about" }, el("h2", { tabIndex: -1 }, title), el("p", null, text)),
    el("div", null, content),
  );
}

// The view. signOut ends the sign-in, and changed gets the Session after a new password.
export function account(main, session, { signOut, changed }) {
  const list = el("div", null, el("p", null, "Loading…"));

  let loads = 0;

  async function load() {
    loads += 1;
    const mine = loads; // an older answer must not replace a newer one
    try {
      const keys = await call("GET", "/keys");
      if (mine !== loads) {
        return;
      }
      list.replaceChildren(
        keys.length
          ? table("Your keys", COLUMNS, keys.map(row))
          : el("p", null, "You have no keys yet."),
      );
    } catch (error) {
      if (mine !== loads) {
        return;
      }
      list.replaceChildren(
        el("p", { className: "problem" }, error.message),
        el("button", { type: "button", className: "quiet", onclick: load }, "Load the keys again"),
      );
    }
  }

  function row(key) {
    const revoke = el(
      "button",
      {
        type: "button",
        className: "quiet",
        "aria-label": `Revoke ${key.name}`,
        onclick: () => remove(key),
      },
      "Revoke",
    );
    return tableRow(COLUMNS, [
      el("span", { className: "long" }, key.name),
      day(key.created_at),
      key.last_used ? day(key.last_used) : "never",
      revoke,
    ]);
  }

  async function remove(key) {
    const question = `Revoke the key ${key.name}? What uses it can no longer reach the server.`;
    if (!(await ask(question, "Revoke"))) {
      return;
    }
    let message = `The key ${key.name} is revoked.`;
    try {
      await call("DELETE", `/keys/${key.id}`);
    } catch (error) {
      if (error.status === 401) {
        return; // the sign-in form is there already
      }
      message = error.message;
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
    "With a key, the localmason command on a computer sends builds in your name. Make one for " +
      "each computer, so that you can revoke it alone.",
    list,
    form([name], "Make the key", async () => {
      let made;
      try {
        made = await call("POST", "/keys", { name: name.input.value.trim() });
      } catch (error) {
        if (error.status === 0) {
          load();
          error.message +=
            " The key may have been made all the same. Then it is in the list: revoke it there, " +
            "as nobody has seen it.";
        }
        throw error;
      }
      name.input.value = "";
      load();
      await showKey(made);
    }),
  );

  main.replaceChildren(
    el("h1", null, "Account"),
    el(
      "div",
      { className: "who" },
      el(
        "p",
        null,
        "You are signed in as ",
        el("strong", null, session.user),
        session.role === "admin" && ", an admin",
        ".",
      ),
      el("button", { type: "button", className: "quiet", onclick: signOut }, "Sign out"),
    ),
    keys,
    section(
      "Password",
      "A new password signs you out everywhere else. Your keys go on working.",
      passwordForm({
        user: session.user,
        button: "Change the password",
        done: (now) => {
          changed(now);
          say("The password is changed. You are signed out everywhere else.");
        },
      }),
      notEncrypted(),
    ),
  );
  load();
}
