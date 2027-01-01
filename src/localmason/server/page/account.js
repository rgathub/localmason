// The Account page: one's keys and password, and signing out.

import { el, say, section } from "./dom.js";
import { keysSection } from "./keys.js";
import { notEncrypted, passwordForm } from "./signin.js";

// The view. signOut ends the sign-in, and changed gets the Session after a new password.
export function account(main, session, { signOut, changed }) {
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
    keysSection({
      path: "/keys",
      about:
        "With a key, the localmason command on a computer sends builds in your name. Make one " +
        "for each computer, so that you can revoke it alone.",
      title: "Your keys",
      none: "You have no keys yet.",
    }),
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
}
