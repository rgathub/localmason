// Requests to the server, and the sign-in that they are sent with.

const TOKEN = "localmason-token";
const PATIENCE = 60_000; // milliseconds: a question to GitHub can take long
const REGULAR_PATIENCE = 15_000; // for what is asked again and again
const AGAIN = 2000; // milliseconds after trouble

// The one text for a server that cannot be reached. Add "Trying again…" only where that is true.
export const AWAY = "The server does not answer.";

// Why the sign-in form is there, if nobody pressed "Sign out".
export const SIGNED_OUT = "You were signed out.";

const MAYBE_CHANGED =
  `${AWAY} Your password may have been changed already: if the old one is refused, sign in with ` +
  "the new one.";

// Every failed request throws this. The message is for the person.
export class ApiError extends Error {
  // status: the HTTP status, or 0 if no answer came. retryAfter: seconds to wait, or null.
  constructor(status, message, retryAfter = null) {
    super(message);
    this.status = status;
    this.retryAfter = retryAfter;
  }
}

// Kept here as well, so that another tab cannot change under which name this one acts.
let token = sessionStorage.getItem(TOKEN) ?? localStorage.getItem(TOKEN);
let replaced = null; // the token before the last change of the password
let changing = Promise.resolve(); // settled once no change of the password is under way
let signedOut = () => {};
let why = SIGNED_OUT; // what to tell if the sign-in ends now
let ahead = 0; // milliseconds that the clock of the server is ahead of the one here
let current = {}; // another object for each sign-in, and for each time without one

// Returns a function that tells whether the sign-in of now still lasts, which it also does after a
// new password. Nothing of one sign-in may show in the next, which can be another person's.
function thisSignIn() {
  const then = current;
  return () => then === current;
}

function another() {
  current = {};
  changing = Promise.resolve();
  why = SIGNED_OUT;
}

// The time by the clock of the server, in milliseconds, as times of the API have to be seen.
export function now() {
  return Date.now() + ahead;
}

// What to do when the sign-in has ended without signOut(): after a time, or as the server says so.
// The handler gets the text that says why.
export function onSignedOut(handler) {
  signedOut = handler;
}

function keep(value, remember) {
  forget();
  token = value;
  (remember ? localStorage : sessionStorage).setItem(TOKEN, value);
}

function forget() {
  for (const storage of [sessionStorage, localStorage]) {
    // Another tab may have signed in again meanwhile.
    if (storage.getItem(TOKEN) === token) {
      storage.removeItem(TOKEN);
    }
  }
  token = null;
}

function end(sent) {
  if (sent && sent === token) {
    const reason = why;
    forget();
    another();
    signedOut(reason);
  }
}

let holding = Promise.resolve(); // settled once nothing is under way that holdSignIn() got

// Let a sign-out in another tab wait here until this promise is settled, which is returned. For what
// ends the sign-in by itself and then shows something that must not get lost.
export function holdSignIn(work) {
  holding = Promise.allSettled([holding, work]);
  return work;
}

// Another tab has signed out, which is for all that share the sign-in.
addEventListener("storage", ({ key, oldValue, newValue }) => {
  if (key === TOKEN && newValue === null) {
    holding.then(() => end(oldValue));
  }
});

// What to tell if the sign-in ends next, in place of SIGNED_OUT. A request that succeeds ends this.
export function explainEnd(reason) {
  why = reason;
}

async function send(method, path, body, sent, patience = PATIENCE) {
  const headers = {};
  if (sent) {
    headers.Authorization = `Bearer ${sent}`;
  }
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
  }
  let response, text;
  try {
    response = await fetch(`/api/v1${path}`, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: AbortSignal.timeout(patience),
    });
    text = await response.text();
  } catch {
    throw new ApiError(0, AWAY);
  }
  const difference = Date.parse(response.headers.get("Date")) - Date.now();
  // The header has only seconds, and the answer took a moment.
  ahead = Math.abs(difference) > 2000 ? difference : 0;
  let data = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    if (response.ok) {
      throw new ApiError(0, AWAY); // something else answered in its place
    }
  }
  if (response.ok) {
    return data;
  }
  const wait = Number(response.headers.get("Retry-After"));
  const error = new ApiError(
    response.status,
    data?.error ?? `The server answered with status ${response.status}.`,
    wait > 0 ? wait : null,
  );
  // Only the check of the sign-in itself adds this, and not that of a password.
  error.notSignedIn = response.status === 401 && response.headers.has("WWW-Authenticate");
  throw error;
}

// Send a request and return the data of the answer, or null if it has none. The path is without
// /api/v1, and body is anything that JSON can hold. Throws an ApiError. An answer that comes after
// the sign-in has ended is never returned: then it throws one with status 401, as for every request
// that the server refuses for that reason. The sign-in form, or the next person's view, is there
// already, so a view that gets a 401 has nothing left to do. Patience is in milliseconds.
export async function call(method, path, body, patience) {
  const sent = token;
  const same = thisSignIn();
  const before = why;
  let data = null;
  let failure = null;
  try {
    data = await send(method, path, body, sent, patience);
  } catch (error) {
    failure = error;
  }
  if (failure?.status === 401 && same()) {
    await changing;
    if (same() && sent && sent === replaced) {
      return call(method, path, body, patience); // it was under way while the password was changed
    }
    if (same()) {
      end(sent);
    }
  }
  if (!same()) {
    throw new ApiError(401, SIGNED_OUT);
  }
  if (failure) {
    throw failure;
  }
  if (before === why) {
    why = SIGNED_OUT; // the sign-in works, so a lost answer to a change does not matter any more
  }
  return data;
}

// Who is signed in, asked of the server: its Session, or null if nobody is.
export async function session() {
  return token ? call("GET", "/session") : null;
}

// Sign in and return the Session. It is kept until the tab is closed, or with remember for longer.
export async function signIn(name, password, remember) {
  const answer = await send("POST", "/session", { name, password, remember });
  keep(answer.token, remember);
  another();
  return answer.session;
}

// Sign out. This browser forgets the sign-in at once; throws later if the server did not confirm.
export async function signOut() {
  const sent = token;
  forget();
  another();
  try {
    await send("DELETE", "/session", undefined, sent);
  } catch (error) {
    if (error.status !== 401) {
      throw error;
    }
  }
}

// Change one's own password and return the Session. All other sign-ins of the user end. As with
// call(), a 401 is thrown if the sign-in has ended meanwhile.
export async function changePassword(old, password) {
  const sent = token;
  const remember = localStorage.getItem(TOKEN) === sent;
  const same = thisSignIn();
  const change = send("POST", "/session/password", { old, new: password }, sent).then((answer) => {
    if (remember && localStorage.getItem(TOKEN) !== sent) {
      end(sent); // another tab has signed out meanwhile, and that is for all of them
    }
    if (!same()) {
      // Nobody waits for the new sign-in any more, so it must not stay valid either.
      send("DELETE", "/session", undefined, answer.token).catch(() => {});
      throw new ApiError(401, SIGNED_OUT);
    }
    replaced = sent;
    why = SIGNED_OUT;
    keep(answer.token, remember);
    return answer.session;
  });
  changing = change.catch(() => {});
  try {
    return await change;
  } catch (error) {
    if (same() && error.notSignedIn) {
      end(sent);
    } else if (same() && error.status === 0) {
      why = MAYBE_CHANGED; // the next request tells, as a change ends this sign-in
      throw new ApiError(0, MAYBE_CHANGED);
    }
    throw error;
  }
}

// Get what repeat() asks for, without waiting long: a server that is gone should show soon.
export function look(path) {
  return call("GET", path, undefined, REGULAR_PATIENCE);
}

// Call ask at once and then again and again, each time so many milliseconds after its end as it
// returns, until it returns null. Never twice at the same time, and not while the tab is hidden.
// trouble gets a message while the server does not answer as it should, and "" once it does.
// Returns {now, stop}: now() asks at once, or right after what is under way. After stop() an
// answer may still come, which ask has to drop.
export function repeat(ask, trouble) {
  let timer, busy, again, over;

  async function turn() {
    clearTimeout(timer);
    if (busy) {
      again = true;
      return;
    }
    if (over || document.hidden) {
      return;
    }
    busy = true;
    again = false;
    let pause = null;
    try {
      pause = await ask();
      if (!over) {
        trouble("");
      }
    } catch (error) {
      if (!over) {
        if (error.status === undefined) { // a mistake of the page, for the console
          trouble("This page has a problem and shows nothing new. Load it again.");
          throw error;
        }
        trouble(`${error.message.replace(/\.$/, "")}. Trying again…`);
        pause = error.retryAfter ? error.retryAfter * 1000 : AGAIN;
      }
    } finally {
      busy = false;
      if (pause === null) {
        stop();
      }
    }
    if (again) {
      turn();
    } else if (!over) {
      timer = setTimeout(turn, pause);
    }
  }

  function seen() {
    if (!document.hidden) {
      turn();
    }
  }

  function stop() {
    over = true;
    clearTimeout(timer);
    document.removeEventListener("visibilitychange", seen);
  }

  document.addEventListener("visibilitychange", seen);
  turn();
  return { now: turn, stop };
}
