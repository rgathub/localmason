// Signing in, and choosing a password. These are shown in place of all views, whatever the address.

import { changePassword, signIn } from "./api.js";
import { el, field, form } from "./dom.js";

const LEAST = 12; // characters of a password, as in passwords.py

// The password that was just signed in with, so that one need not type it again to choose another.
let typed = null;

// A note to show where a password is typed, or false with HTTPS.
export function notEncrypted() {
  return (
    location.protocol === "http:" &&
    el(
      "p",
      { className: "note" },
      "This page is not encrypted: others in your network could read what you type. " +
        "Your password should be one that you use nowhere else.",
    )
  );
}

// Show the sign-in form, with a message above it if there is one. done gets the Session. Returns a
// function that puts another message there, which does nothing once the form is gone.
export function showSignIn(main, message, done) {
  typed = null;
  const name = field(
    "Name",
    { autocomplete: "username", autocapitalize: "none", spellcheck: false, name: "username" },
    { check: (value) => (value.trim() ? "" : "Type your name.") },
  );
  const password = field(
    "Password",
    { type: "password", autocomplete: "current-password", name: "password" },
    { check: (value) => (value ? "" : "Type your password.") },
  );
  const remember = el("input", { type: "checkbox" });

  async function submit() {
    try {
      const session = await signIn(name.input.value.trim(), password.input.value, remember.checked);
      typed = session.must_change_password ? password.input.value : null;
      done(session);
    } catch (error) {
      if (error.status === 401) {
        password.input.value = "";
        password.input.focus();
      }
      throw error;
    }
  }

  const place = el("p", { className: "message", role: "alert" });
  main.replaceChildren(
    el(
      "div",
      { className: "narrow" },
      el("h1", null, "Sign in"),
      place,
      form(
        [
          name,
          password,
          el("label", { className: "check" }, remember, "Remember on this device"),
        ],
        "Sign in",
        submit,
      ),
      notEncrypted(),
    ),
  );
  name.input.focus();
  const tell = (text) => {
    place.textContent = text;
  };
  tell(message); // once it is in the page, so that a screen reader says it
  return tell;
}

// A form for a new password. user is who signs in with it, and known the old password if it need
// not be asked for, which is otherwise labelled with oldLabel. done gets the Session.
export function passwordForm({ user, button, known = null, oldLabel = "Old password", done }) {
  const old = field(
    oldLabel,
    { type: "password", autocomplete: "current-password" },
    { check: (value) => (value ? "" : "Type it here.") },
  );
  const password = field(
    "New password",
    { type: "password", autocomplete: "new-password" },
    {
      hint: `At least ${LEAST} characters. A few words in a row are good.`,
      check: (value) => ([...value].length < LEAST ? "This is too short." : ""),
    },
  );
  const again = field(
    "New password again",
    { type: "password", autocomplete: "new-password" },
    { check: (value) => (value === password.input.value ? "" : "This is not the same as above.") },
  );

  async function submit() {
    let session;
    try {
      session = await changePassword(known ?? old.input.value, password.input.value);
    } catch (error) {
      if (error.status === 401) {
        old.input.value = "";
        old.input.focus();
      }
      throw error;
    }
    for (const each of [old, password, again]) {
      each.input.value = "";
    }
    done(session);
  }

  // Not seen, but tells a password manager whose password this is.
  const name = el("input", { type: "text", autocomplete: "username", value: user, hidden: true });
  const shown = known === null ? [old, password, again] : [password, again];
  return form([name, ...shown], button, submit);
}

// Show only the form for a new password, as the server allows nothing else until there is one.
export function showFirstPassword(main, session, done, leave) {
  main.replaceChildren(
    el(
      "div",
      { className: "narrow" },
      el("h1", null, "Choose a password"),
      el(
        "p",
        null,
        "You are signed in as ",
        el("strong", null, session.user),
        " with a password that was only for the start. Choose your own to go on.",
      ),
      passwordForm({
        user: session.user,
        button: "Save the password",
        known: typed,
        oldLabel: "The password you signed in with",
        done: (changed) => {
          typed = null;
          done(changed);
        },
      }),
      notEncrypted(),
      el("button", { type: "button", className: "quiet", onclick: leave }, "Sign out"),
    ),
  );
  main.querySelector("input:not([hidden])").focus();
}
