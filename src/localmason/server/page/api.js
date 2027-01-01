// Requests to the server, and the sign-in that they are sent with.

const TOKEN = "localmason-token";
const PATIENCE = 60_000; // milliseconds: a question to GitHub can take long
const REGULAR_PATIENCE = 15_000; // for what is asked again and again
const AGAIN = 2000; // milliseconds after trouble

// The one text for a server that cannot be reached. Add "Trying again…" only where that is true.
export const AWAY = "The server does not answer.";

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

// What to do when the sign-in has ended without signOut(): after a time, or as the server says so.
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
    forget();
    signedOut();
  }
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
// /api/v1, and body is anything that JSON can hold. Throws an ApiError.
export async function call(method, path, body, patience) {
  const sent = token;
  try {
    return await send(method, path, body, sent, patience);
  } catch (error) {
    if (error.status === 401) {
      await changing;
      if (sent && sent === replaced && token) {
        return call(method, path, body, patience); // it was under way while the password was changed
      }
      end(sent);
    }
    throw error;
  }
}

// Who is signed in, asked of the server: its Session, or null if nobody is.
export async function session() {
  return token ? call("GET", "/session") : null;
}

// Sign in and return the Session. It is kept until the tab is closed, or with remember for longer.
export async function signIn(name, password, remember) {
  const answer = await send("POST", "/session", { name, password, remember });
  keep(answer.token, remember);
  return answer.session;
}

// Sign out. This browser forgets the sign-in in any case; throws if the server did not confirm.
export async function signOut() {
  const sent = token;
  forget();
  try {
    await send("DELETE", "/session", undefined, sent);
  } catch (error) {
    if (error.status !== 401) {
      throw error;
    }
  }
}

// Change one's own password and return the Session. All other sign-ins of the user end.
export async function changePassword(old, password) {
  const sent = token;
  const remember = localStorage.getItem(TOKEN) === sent;
  const change = send("POST", "/session/password", { old, new: password }, sent).then((answer) => {
    replaced = sent;
    keep(answer.token, remember);
    return answer.session;
  });
  changing = change.catch(() => {});
  try {
    return await change;
  } catch (error) {
    if (error.notSignedIn) {
      end(sent);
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
