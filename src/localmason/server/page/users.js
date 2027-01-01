// The pages for admins: all accounts, and one of them.
//
// An answer may come when the same person has gone to another view: its heading is then no longer in
// the page. So look at that after each answer, before anything shows. After the sign-in has ended,
// call() sees to that.

import { ApiError, call, explainEnd, holdSignIn, session, SIGNED_OUT } from "./api.js";
import {
  ask,
  closeDialogOf,
  day,
  el,
  field,
  form,
  newId,
  oneAtATime,
  refill,
  say,
  secret,
  section,
  show,
  table,
  tableRow,
} from "./dom.js";
import { keysSection } from "./keys.js";

const COLUMNS = ["Name", "Role", "Projects", "Keys", "State"];
const ALL = "all projects";
const ABOUT_ROLES =
  "A user sends builds to the projects that are ticked, and sees only their own. An admin may " +
  "use all projects, sees all builds, and manages the queue and the users.";

const pathOf = (name) => `/users/${encodeURIComponent(name)}`;
const addressOf = (name) => `#/users/${encodeURIComponent(name)}`;
const sameName = (one, other) => one.toLowerCase() === other.toLowerCase(); // as the server does

// The error for an answer that was lost, which tells what may have happened all the same.
function unsure(error, text) {
  error.message += ` ${text}`;
  return error;
}

// As refresh() of app.js, after a change that is done: a failure is no longer one of that change.
async function lookAgain(refresh) {
  try {
    await refresh();
  } catch (error) {
    if (error.status === undefined) {
      throw error; // a mistake of the page, for the console
    }
  }
}

// Returns {send, alone} for the view with this heading. send() is call(), but sends nothing once the
// view has gone. If the caller is no longer an admin, the page goes on with what they may still do.
//
// alone(work) is for what can end one's own sign-in. work(send) gets its own way to send, and nothing
// else of the view is sent until it is done, nor is anything under way when it begins. Any other
// request would be refused then, and the sign-in form would come in place of what work() has to show.
function sender(heading, refresh) {
  const going = new Set();
  let gate = Promise.resolve(); // settled once nobody is alone

  function check() {
    if (!heading.isConnected) {
      throw new ApiError(401, SIGNED_OUT); // as call() does, when nobody waits for the answer
    }
  }

  async function sendNow(method, path, body) {
    check();
    try {
      return await call(method, path, body);
    } catch (error) {
      if (error.status === 403 && heading.isConnected) {
        const now = await session().catch(() => null);
        if (now && now.role !== "admin" && heading.isConnected) {
          await lookAgain(refresh);
          say(error.message);
        }
      }
      throw error;
    }
  }

  async function send(...request) {
    await gate;
    const answer = sendNow(...request);
    going.add(answer);
    try {
      return await answer;
    } finally {
      going.delete(answer);
    }
  }

  function alone(work) {
    const earlier = gate;
    const result = earlier.then(async () => {
      await Promise.allSettled(going);
      return work(sendNow);
    });
    gate = result.then(
      () => {},
      () => {},
    );
    return result;
  }

  return { send, alone };
}

// Returns a function that puts what load() gives into a place. If that fails, it says why there,
// with a button to try again. Only the answer to the last call of it counts.
function loader(place, button, load) {
  let asked = 0;
  return async function fill() {
    asked += 1;
    const number = asked;
    let content;
    let again = null;
    let mistake = null;
    try {
      content = [await load()];
    } catch (error) {
      again = el("button", { type: "button", className: "quiet", onclick: fill }, button);
      content = [el("p", { className: "problem" }, error.message), again];
      mistake = error.status === undefined ? error : null; // one of the page, for the console
    }
    if (number === asked) {
      refill(place, content, again);
    }
    if (mistake) {
      throw mistake;
    }
  };
}

function showPassword(name, password) {
  return show(
    `The one-time password of ${name}`,
    el("p", null, "Copy it now: it is not shown again."),
    secret("One-time password", password),
    el(
      "p",
      null,
      `It is for signing in at ${location.origin}, where the page then asks for a password of ` +
        "one's own.",
    ),
  );
}

// The fields for a role and the projects, which are those of the configuration. Returns {row, fill,
// role, ticked}: the row for form(), fill(role, projects) to set them, and two functions to read
// them. A project that is allowed and not in the configuration is there too, and so can stay.
function rightsFields(projects) {
  const group = newId();
  const radio = (value) => el("input", { type: "radio", name: group, value, onchange: draw });
  const user = radio("user");
  const admin = radio("admin");
  let boxes = []; // of [project, checkbox]
  const choices = el("div");
  const all = el("p", null, ALL);

  function choice([name, box]) {
    const text = projects.includes(name) ? name : `${name} (not in the configuration)`;
    return el("label", { className: "check" }, box, el("span", { className: "long" }, text));
  }

  function draw() {
    choices.hidden = admin.checked;
    all.hidden = !admin.checked;
  }

  function fill(role, allowed) {
    user.checked = role === "user";
    admin.checked = role === "admin";
    boxes = [...new Set([...projects, ...allowed])].map((name) => [
      name,
      el("input", { type: "checkbox", checked: allowed.includes(name) }),
    ]);
    choices.replaceChildren(
      ...(boxes.length
        ? boxes.map(choice)
        : [el("p", null, "The configuration has no projects yet.")]),
    );
    draw();
  }

  fill("user", []);
  return {
    row: el(
      "div",
      null,
      el(
        "fieldset",
        null,
        el("legend", null, "Role"),
        el("label", { className: "check" }, user, "User"),
        el("label", { className: "check" }, admin, "Admin"),
      ),
      el("fieldset", null, el("legend", null, "Projects"), choices, all),
    ),
    fill,
    role: () => (admin.checked ? "admin" : "user"),
    ticked: () => boxes.filter(([, box]) => box.checked).map(([name]) => name),
  };
}

function stateOf(user) {
  if (user.disabled) {
    return el("strong", { className: "off" }, "disabled");
  }
  return user.must_change_password ? "has a one-time password" : "active";
}

// The view of all accounts. refresh asks again who is signed in, and shows what they may see.
export function usersPage(main, { refresh }) {
  const heading = el("h1", { tabIndex: -1 }, "Users");
  const { send } = sender(heading, refresh);
  const list = el("div", { className: "accounts" }, el("p", null, "Loading…"));
  const add = el("div", null, el("p", null, "Loading…"));

  const row = (user) =>
    tableRow(COLUMNS, [
      el("a", { className: "long", href: addressOf(user.name) }, user.name),
      user.role,
      el(
        "span",
        { className: "long" },
        user.role === "admin" ? ALL : user.projects.join(", ") || "none",
      ),
      String(user.keys),
      stateOf(user),
    ]);
  const load = loader(list, "Load the users again", async () =>
    table("Users", COLUMNS, (await send("GET", "/users")).map(row)),
  );

  function newUser(projects) {
    const name = field(
      "Name of the new user",
      { autocapitalize: "none", spellcheck: false, autocomplete: "off" },
      { check: (value) => (value.trim() ? "" : "Give the user a name.") },
    );
    const rights = rightsFields(projects);
    return form([name, rights], "Make the account", async () => {
      const role = rights.role();
      let made;
      try {
        made = await send("POST", "/users", {
          name: name.input.value.trim(),
          role,
          projects: role === "admin" ? [] : rights.ticked(),
        });
      } catch (error) {
        if (error.status === 0 && heading.isConnected) {
          load();
          throw unsure(
            error,
            "The account may have been made all the same. If it is in the list, open it and " +
              "reset its password.",
          );
        }
        throw error;
      }
      if (!heading.isConnected) {
        return;
      }
      name.input.value = "";
      rights.fill("user", []);
      load();
      await showPassword(made.user.name, made.password);
    });
  }

  main.replaceChildren(
    heading,
    list,
    section(
      "New user",
      `${ABOUT_ROLES} You get a one-time password to pass on, with which they choose their own.`,
      add,
    ),
  );
  load();
  loader(add, "Load the projects again", async () =>
    newUser((await send("GET", "/projects")).map((project) => project.name)),
  )();
}

// The view of one account. The address may write its name with other capitals.
export function userPage(main, who, name, { refresh }) {
  const heading = el("h1", { className: "long", tabIndex: -1 }, name);
  const { send, alone } = sender(heading, refresh);
  const place = el("div", null, el("p", null, "Loading…"));

  async function find() {
    const users = await send("GET", "/users");
    return users.find((user) => sameName(user.name, name));
  }

  main.replaceChildren(
    el("p", { className: "back" }, el("a", { href: "#/users" }, "All users")),
    heading,
    place,
  );
  loader(place, "Load the account again", async () => {
    const [user, projects] = await Promise.all([find(), send("GET", "/projects")]);
    if (!user) {
      return el("p", { className: "long" }, `There is no user named ${name}.`);
    }
    heading.textContent = user.name;
    const names = projects.map((project) => project.name);
    const own = user.name === who.user;
    return el("div", null, parts(user, names, { heading, own, send, alone, find, refresh }));
  })();
}

// All of one account. own is true for that of the signed-in admin, and find asks for it anew.
function parts(user, projects, { heading, own, send, alone, find, refresh }) {
  const { name } = user;
  const path = pathOf(name);
  const state = el("p");
  const rights = rightsFields(projects);
  let shown; // the account as the page shows it
  let last = Promise.resolve();
  let settled = Promise.resolve(); // once nothing that began with firstOfAll() is under way

  // For what may end one's own sign-in, with its question. No other dialog may open before its end:
  // it would stand before a new password, and whoever leaves the page then never sees that.
  function firstOfAll(work) {
    return async () => {
      const result = work();
      settled = Promise.allSettled([settled, result]);
      await result;
    };
  }

  // Do one thing after the other, so that an older answer never comes after a newer one.
  function inTurn(work) {
    const turn = last.then(work);
    last = turn.catch(() => {});
    return turn;
  }

  function fill(now) {
    shown = now;
    state.replaceChildren(
      now.role === "admin" ? "Admin" : "User",
      ", made on ",
      day(now.created_at),
      ". State: ",
      stateOf(now),
      ".",
    );
    rights.fill(now.role, now.projects);
    disable.hidden = now.disabled;
    enable.hidden = !now.disabled;
  }

  // Show the account as it is now. If that cannot be found out, all stays as it is.
  async function look() {
    const now = await find().catch(() => null);
    if (now) {
      fill(now);
    }
  }

  // Send what ends one's own sign-in or rights, and call done() with the answer. If that is lost, the
  // next request may lead to the sign-in form: so explain it before that, with maybe. late() is called
  // in place of done() if the view has gone.
  function sendAlone(method, address, body, maybe, done, late = () => {}) {
    const work = alone(async (sendNow) => {
      let answer;
      try {
        answer = await sendNow(method, address, body);
      } catch (error) {
        if (error.status === 0 && heading.isConnected) {
          unsure(error, maybe);
          await show("It is not known what happened", el("p", null, error.message));
          if (heading.isConnected) {
            await lookAgain(refresh);
          }
        }
        throw error;
      }
      if (heading.isConnected) {
        await done(answer);
      } else {
        late();
      }
    });
    return holdSignIn(work);
  }

  function leave(body) {
    const maybe = body.disabled
      ? "Your account may have been disabled all the same. Then another admin can enable it again, " +
        `or the command "localmason-admin user enable ${name}" on the server.`
      : "You may no longer be an admin all the same. Then another admin can make you one again, " +
        `or the command "localmason-admin user role ${name} admin" on the server.`;
    return sendAlone("PATCH", path, body, maybe, async () => {
      await lookAgain(refresh);
      if (!body.disabled) {
        say("You are no longer an admin.");
      }
    });
  }

  // Send a change, and show the account as it is then. True if it is still there to be seen.
  async function change(body, message) {
    const leaving = own && (body.disabled || body.role === "user");
    let now = null;
    try {
      now = await (leaving ? leave(body) : send("PATCH", path, body));
    } catch (error) {
      const lost = error.status === 0 && !leaving;
      if (heading.isConnected && (lost || error.status === 422)) {
        await look(); // another admin may have changed it
      }
      throw lost ? unsure(error, "The change may have been made all the same.") : error;
    }
    if (leaving || !heading.isConnected) {
      return false;
    }
    fill(now);
    say(message);
    return true;
  }

  async function save() {
    const role = rights.role();
    const ticked = role === "admin" ? shown.projects : rights.ticked();
    const added = ticked.filter((project) => !shown.projects.includes(project));
    const taken = shown.projects.filter((project) => !ticked.includes(project));
    const body = role === shown.role ? {} : { role };
    if (!body.role && added.length + taken.length === 0) {
      say("There is nothing to save.");
      return;
    }
    if (body.role === "user") {
      const question = own
        ? "Take away your own admin rights? You can no longer manage users or see the builds of " +
          "others. Your queued builds of projects that are not ticked are cancelled, and you no " +
          "longer see the old ones."
        : `Make ${name} a user? They can no longer manage users or see the builds of others, ` +
          "their queued builds of projects that are not ticked are cancelled, and they no longer " +
          "see the old ones.";
      if (!(await ask(question, own ? "Take them away" : "Make them a user"))) {
        return;
      }
    } else if (taken.length) {
      const one = taken.length === 1;
      const question =
        `Take ${taken.join(", ")} away from ${name}? Their queued builds of ` +
        `${one ? "it" : "them"} are cancelled, and they no longer see the old ones.`;
      if (!(await ask(question, one ? "Take it away" : "Take them away"))) {
        return;
      }
    }
    await inTurn(async () => {
      if (added.length || taken.length) {
        // The server takes the whole list, so start from that of now: another admin may have
        // changed it.
        const now = (await find()) ?? shown;
        const kept = now.projects.filter((project) => !taken.includes(project));
        body.projects = [...new Set([...kept, ...added])];
      }
      await change(body, `${name} is changed.`);
    });
  }

  async function reset() {
    const question = own
      ? "Reset your own password? You are signed out everywhere, also here, and sign in again " +
        "with a one-time password that shows next. Your keys go on working."
      : `Reset the password of ${name}? They are signed out everywhere, and need the one-time ` +
        "password that shows next. Their keys go on working.";
    if (!(await ask(question, "Reset it"))) {
      return;
    }
    if (own) {
      const way =
        "another admin can reset it again, or the command " +
        `"localmason-admin user reset ${name}" on the server.`;
      const maybe =
        "Your password may have been reset all the same. Then you are signed out, and " + way;
      const done = async ({ password }) => {
        await showPassword(name, password);
        if (heading.isConnected) {
          await lookAgain(refresh);
        }
      };
      await sendAlone("POST", `${path}/reset`, undefined, maybe, done, () =>
        explainEnd(
          `${SIGNED_OUT} Your password was reset, and you left before the new one showed: ${way}`,
        ),
      );
      return;
    }
    let made;
    try {
      made = await send("POST", `${path}/reset`);
    } catch (error) {
      if (error.status === 0) {
        await inTurn(look);
        unsure(
          error,
          "The password may have been reset all the same. Reset it again to get one that shows.",
        );
      }
      throw error;
    }
    if (heading.isConnected) {
      await showPassword(name, made.password);
      await inTurn(look);
    }
  }

  async function setDisabled(disabled) {
    const question = own
      ? "Disable your own account? You are signed out, your keys stop working, and your queued " +
        "builds are cancelled. Builds that run go on. Only another admin can enable it again."
      : `Disable ${name}? They are signed out, their keys stop working, and their queued builds ` +
        "are cancelled. Builds that run go on.";
    if (disabled && !(await ask(question, "Disable it"))) {
      return;
    }
    const message = `${name} is ${disabled ? "disabled" : "enabled"}.`;
    if (await inTurn(() => change({ disabled }, message))) {
      (disabled ? enable : disable).querySelector("button").focus(); // the other one is hidden
    }
  }

  const disable = quietForm("Disable the account", firstOfAll(() => setDisabled(true)));
  const enable = quietForm("Enable the account", () => setDisabled(false));
  fill(user);
  return [
    state,
    section("Role and projects", ABOUT_ROLES, form([rights], "Save", firstOfAll(save))),
    section(
      "Password",
      "If it is forgotten, a one-time password takes its place. That ends all sign-ins of the " +
        "account.",
      quietForm("Reset the password", own ? firstOfAll(reset) : reset),
    ),
    section(
      "Access",
      "A disabled account cannot sign in or send builds, and its keys do not work. Accounts are " +
        "not deleted, so that old builds keep their owner.",
      disable,
      enable,
    ),
    keysSection({
      path: `${path}/keys`,
      about:
        "With a key, the localmason command on a computer sends builds in the name of this " +
        "account.",
      title: `Keys of ${name}`,
      none: "This account has no keys yet.",
      send,
      more: (key, done) => giveButton(key, done, {
          heading,
          owner: name,
          send,
          settled: () => settled,
        }),
    }),
  ];
}

// A form that is only a button, which is not the main thing to do on its page.
function quietForm(button, submit) {
  const made = form([], button, submit);
  made.querySelector("button").className = "quiet";
  return made;
}

function giveButton(key, done, { heading, owner, send, settled }) {
  async function give() {
    let users;
    try {
      users = await send("GET", "/users");
    } catch (error) {
      if (heading.isConnected) {
        say(error.message);
      }
      return;
    }
    for (let seen; seen !== settled(); ) { // more may have begun meanwhile
      seen = settled();
      await seen;
    }
    if (!heading.isConnected) {
      return;
    }
    const others = users.filter((user) => user.name !== owner);
    if (others.length === 0) {
      say("There is no other account.");
      return;
    }
    const receiver = field("Account", null, {
      tag: "select",
      choices: others.map(({ name, disabled }) => [name, disabled ? `${name} (disabled)` : name]),
    });

    async function submit() {
      const to = receiver.input.value;
      let message = `The key ${key.name} is ${to}'s now.`;
      try {
        await send("POST", `${pathOf(owner)}/keys/${key.id}/give`, { to });
      } catch (error) {
        if (error.status === 0) {
          unsure(error, "The key may have been given all the same.");
        } else if (error.status !== 404) { // that one is gone, so the list is old
          throw error;
        }
        message = error.message;
      }
      closeDialogOf(receiver.input);
      await done(message);
    }

    await show(
      `Give the key ${key.name} to another account`,
      el(
        "p",
        null,
        "The builds that were sent with it go along. Queued ones are cancelled if the other " +
          "account may not use their project.",
      ),
      form([receiver], "Give the key", submit),
    );
  }

  return el(
    "button",
    {
      type: "button",
      className: "quiet",
      "aria-label": `Give ${key.name} to another account`,
      onclick: oneAtATime(give),
    },
    "Give",
  );
}
