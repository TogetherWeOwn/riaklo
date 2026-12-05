const requestId = document.querySelector('meta[name="request-id"]').content;
const status = document.querySelector("#status");
if (location.pathname === "/logout" && location.search) {
  history.replaceState(null, "", "/logout");
}

// Every failure names the step, says what to do next and quotes a request ID.
const STEPS = {
  confirm: "Confirm sign-in link",
  authenticate: "Sign in with a passkey",
  register: "Add a passkey",
};

function link(href, label) {
  const anchor = document.createElement("a");
  anchor.href = href;
  anchor.textContent = label;
  anchor.setAttribute("data-retry", "");
  return anchor;
}

function tryAgain(action) {
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = "Try again";
  button.setAttribute("data-retry", "");
  button.addEventListener("click", action);
  return button;
}

function showFailure(step, message, retry, id = requestId) {
  const label = document.createElement("strong");
  label.setAttribute("data-failure-step", "");
  label.textContent = step;
  status.replaceChildren(label, `: ${message} Request ID ${id}. `, retry);
}

// Transient failures keep the same page and offer the same action again.
function transient(error) {
  if (error.code === "network") return "You appear to be offline. Check your connection.";
  if (error.status === 429) return "Too many attempts. Wait a minute.";
  if (error.status >= 500) return "Sign-in is temporarily unavailable.";
}

async function post(path, body) {
  const options = { method: "POST" };
  if (body instanceof URLSearchParams) {
    options.body = body;
  } else if (body) {
    options.headers = { "Content-Type": "application/json" };
    options.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch(path, options);
  } catch {
    throw Object.assign(new Error(), { code: "network" });
  }
  const result = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw Object.assign(new Error(), {
      code: result.error,
      requestId: response.headers.get("X-Request-ID") || result.request_id,
      status: response.status,
    });
  }
  return result;
}

const CONFIRM_FAILURES = {
  terms_acceptance_required: "The Terms have changed. Reopen your sign-in link to review and accept the current Terms.",
  link_expired: "This sign-in link has expired. Links work for 10 minutes.",
  link_used: "This sign-in link was already used or has expired. Each link works once, for 10 minutes.",
  wrong_browser: "This link was requested in another browser or device, or its sign-in page expired. Open the link where you asked for it, or send a new link from this one.",
  signin_expired: "The sign-in page that requested this link has expired or finished.",
  invalid_link: "This link is incomplete. Open the whole link from your email.",
};

const confirm = document.querySelector('[data-action="confirm"]');
if (confirm) {
  const token = location.hash.slice(1);
  history.replaceState(null, "", "/signin/confirm");
  if (/^[A-Za-z0-9_-]{43}$/.test(token)) {
    const submit = confirm.querySelector('button[type="submit"]');
    confirm.hidden = false;
    confirm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const fields = new URLSearchParams(new FormData(confirm));
      fields.set("token", token);
      submit.disabled = true;
      status.textContent = "";
      try {
        const result = await post("/signin/confirm", fields);
        location.assign(result.next);
      } catch (error) {
        const id = error.requestId || requestId;
        const wait = transient(error);
        if (wait) {
          showFailure(STEPS.confirm, wait, tryAgain(() => confirm.requestSubmit()), id);
        } else {
          const message = CONFIRM_FAILURES[error.code] || "This sign-in link could not be used.";
          showFailure(STEPS.confirm, message, link("/signin", "Send a new sign-in link"), id);
        }
        submit.disabled = false;
      }
    });
  } else {
    showFailure(STEPS.confirm, "Open the whole link from your email.", link("/signin", "Send a new sign-in link"));
  }
}

function decode(value) {
  return Uint8Array.from(atob(value.replaceAll("-", "+").replaceAll("_", "/")), (c) => c.charCodeAt(0));
}

function encode(value) {
  return btoa(String.fromCharCode(...new Uint8Array(value)))
    .replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "");
}

function parseOptions(options, register) {
  const parse = register
    ? PublicKeyCredential.parseCreationOptionsFromJSON
    : PublicKeyCredential.parseRequestOptionsFromJSON;
  if (parse) return parse.call(PublicKeyCredential, options);

  const decodeIds = (ids) => ids?.map((credential) => ({ ...credential, id: decode(credential.id) }));
  if (register) {
    return {
      ...options,
      challenge: decode(options.challenge),
      user: { ...options.user, id: decode(options.user.id) },
      excludeCredentials: decodeIds(options.excludeCredentials),
    };
  }
  return { ...options, challenge: decode(options.challenge), allowCredentials: decodeIds(options.allowCredentials) };
}

function credentialJSON(credential, register) {
  if (credential.toJSON) return credential.toJSON();

  const { response } = credential;
  const data = { clientDataJSON: encode(response.clientDataJSON) };
  if (register) {
    data.attestationObject = encode(response.attestationObject);
  } else {
    data.authenticatorData = encode(response.authenticatorData);
    data.signature = encode(response.signature);
    data.userHandle = response.userHandle === null ? null : encode(response.userHandle);
  }
  return {
    id: credential.id,
    rawId: encode(credential.rawId),
    response: data,
    type: credential.type,
    clientExtensionResults: credential.getClientExtensionResults(),
  };
}

for (const name of ["register", "authenticate"]) {
  const button = document.querySelector(`[data-action="${name}"]`);
  if (!button || !window.PublicKeyCredential || !navigator.credentials) continue;
  const register = name === "register";
  button.hidden = false;
  button.addEventListener("click", async () => {
    button.disabled = true;
    status.textContent = "";
    let options;
    let credential;
    try {
      options = await post(`/passkeys/${name}/options`);
      const publicKey = parseOptions(options, register);
      credential = register
        ? await navigator.credentials.create({ publicKey })
        : await navigator.credentials.get({ publicKey });
      if (!credential) return;
      const result = await post(`/passkeys/${name}/verify`, {
        challenge: options.challenge,
        credential: credentialJSON(credential, register),
      });
      if (register) status.textContent = "Passkey added.";
      else location.assign(result.next);
    } catch (error) {
      if (!register && error.status === 404 && credential && PublicKeyCredential.signalUnknownCredential) {
        await PublicKeyCredential.signalUnknownCredential({
          rpId: options.rpId,
          credentialId: credential.id,
        }).catch(() => {});
      }
      const again = tryAgain(() => button.click());
      const code = error.code || error.name;
      const failure = transient(error)
        ? [transient(error), again]
        : {
          NotAllowedError: ["Passkey use was cancelled or timed out.", again],
          InvalidStateError: ["This passkey may already be registered.", again],
          expired_signin: ["This sign-in page has expired. If you came from an app, return to it and choose sign in again.", link("/signin", "Start sign-in again")],
          invalid_challenge: ["The passkey prompt took too long.", again],
          unknown_passkey: ["This passkey is not registered here. It may have been removed. Email yourself a sign-in link instead.", link("/signin", "Start sign-in again")],
          recent_signin_required: ["Sign out and sign in again before adding a passkey.", link("/logout", "Sign out, then sign in again")],
          passkey_limit: ["This account already has the maximum number of passkeys.", again],
        }[code] || ["The passkey could not be used.", again];
      showFailure(STEPS[name], failure[0], failure[1], error.requestId || requestId);
    } finally {
      button.disabled = false;
    }
  });
}
