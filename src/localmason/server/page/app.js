// The start of the page: who is signed in, the menu, and which view is shown for an address.

import { AWAY, onSignedOut, session, signOut } from "./api.js";
import { account } from "./account.js";
import { build } from "./build.js";
import { builds } from "./builds.js";
import { closeDialogs, el } from "./dom.js";
import { newBuild } from "./newbuild.js";
import { showFirstPassword, showSignIn } from "./signin.js";
import { storagePage } from "./storage.js";
import { userPage, usersPage } from "./users.js";

const RETRY = 2000; // milliseconds between tries to reach the server at the start
const HOME = "#/";

const anybody = () => true;
const admins = (who) => who.role === "admin";
const MENU = [
  ["Builds", HOME, /^#\/((builds|new)(\/.*)?)?$/, anybody],
  ["Users", "#/users", /^#\/users/, admins],
  ["Storage", "#/storage", /^#\/storage$/, admins],
  ["Account", "#/account", /^#\/account$/, anybody],
];

const views = []; // of [pattern, render, allowed]
const main = document.querySelector("main");
const menu = document.querySelector("nav");
let current = null; // the Session, or null
let stop = null; // ends the view that is shown

// Add a view. Pattern is a regular expression for all of the address from "#" on, and render(main,
// session, ...parts) fills the empty main at once and gets what the groups of the pattern match,
// decoded. It may return a function that stops its timers, which is called when the view goes: also
// when the sign-in ends. What a view has asked for with call() is not answered after that end, but
// after a change to another view it is: a view that minds sets a flag in that function.
// Who is not allowed, which a function of the session tells, gets to the builds instead.
export function view(pattern, render, allowed = anybody) {
  views.push([pattern, render, allowed]);
}

// Ask the server again who is signed in, and show the view anew with what they may do now. Throws
// as call() does, and does nothing if the sign-in has ended.
export async function refresh() {
  const who = await session();
  if (who) {
    enter(who);
  }
}

function enter(who) {
  current = who;
  draw();
  focusHeading();
}

// So that a keyboard and a screen reader go on from there.
function focusHeading() {
  if (current && !current.must_change_password) {
    const heading = main.querySelector("h1");
    heading.tabIndex = -1;
    heading.focus();
  }
}

function leave() {
  stop?.();
  stop = null;
  closeDialogs();
  main.replaceChildren();
}

function find(address) {
  for (const [pattern, render, allowed] of views) {
    const match = pattern.exec(address);
    if (match && allowed(current)) {
      try {
        return [render, match.slice(1).map(decodeURIComponent)];
      } catch {
        return null; // it is not encoded as it should be
      }
    }
  }
  return null;
}

function drawMenu() {
  const shown = current && !current.must_change_password;
  menu.hidden = !shown;
  menu.replaceChildren(
    ...(shown ? MENU : [])
      .filter(([, , , allowed]) => allowed(current))
      .map(([text, address, pattern]) =>
        el("a", { href: address, "aria-current": pattern.test(location.hash) && "page" }, text),
      ),
  );
}

function setTitle() {
  document.title = `${main.querySelector("h1").textContent} – LocalMason`;
}

function draw() {
  leave();
  if (current && !current.must_change_password) {
    let found = find(location.hash);
    if (!found) {
      history.replaceState(null, "", HOME);
      found = find(HOME);
    }
    const [render, parts] = found;
    stop = render(main, current, ...parts) ?? null;
  } else if (current) {
    showFirstPassword(main, current, enter, goOut);
  } else {
    showSignIn(main, "", enter);
  }
  drawMenu();
  setTitle();
}

function askToSignIn(message) {
  current = null;
  leave();
  document.getElementById("messages").replaceChildren(); // it is not for the next person
  const tell = showSignIn(main, message, enter);
  drawMenu();
  setTitle();
  return tell;
}

function goOut() {
  const done = signOut();
  // The next one may be somebody else. An address that one was sent back from stays.
  history.replaceState(null, "", HOME);
  const tell = askToSignIn("");
  done.catch(() =>
    tell(
      "You are signed out in this browser. The server did not confirm it, so the sign-in may " +
        "still be valid there until its time is over.",
    ),
  );
}

view(/^#\/$/, (place, who) => builds(place, who, { refresh }));
view(/^#\/builds\/(\d{1,18})$/, build);
view(/^#\/new$/, newBuild);
view(/^#\/new\/(\d{1,18})$/, newBuild); // filled as this build
view(/^#\/users$/, (place) => usersPage(place, { refresh }), admins);
view(
  /^#\/users\/([^/]+)$/,
  (place, who, name) => userPage(place, who, name, { refresh }),
  admins,
);
view(/^#\/storage$/, (place) => storagePage(place, { refresh }), admins);
view(/^#\/account$/, (place, who) =>
  account(place, who, {
    signOut: goOut,
    changed: (now) => {
      current = now;
    },
  }),
);

onSignedOut(askToSignIn);

// The forms in place of a view stay as they are, and the address counts after them.
addEventListener("hashchange", () => {
  if (current && !current.must_change_password) {
    draw();
    focusHeading();
  }
});

async function start() {
  for (;;) {
    let pause = RETRY;
    try {
      current = await session();
      draw();
      return;
    } catch (error) {
      if (error.status === 401) {
        return; // the sign-in form is there already
      }
      if (error.status === undefined) {
        throw error; // a mistake of the page, for the console
      }
      if (error.retryAfter) {
        pause = error.retryAfter * 1000;
      }
      const message = `${error.status === 0 ? AWAY : `${error.message}.`} Trying again…`;
      if (main.textContent !== message) { // else a screen reader would repeat it
        main.replaceChildren(el("p", { role: "alert" }, message));
      }
    }
    await new Promise((done) => setTimeout(done, pause));
  }
}

start();
