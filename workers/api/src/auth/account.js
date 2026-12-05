const requestId = document.querySelector('meta[name="request-id"]').content;
const status = document.querySelector("#status");
if (location.pathname === "/logout" && location.search) {
  history.replaceState(null, "", "/logout");
}

function showError(message, id = requestId) {
  status.textContent = `${message} Request ID ${id}.`;
}

async function post(path, body) {
  const options = { method: "POST" };
  if (body instanceof URLSearchParams) {
    options.body = body;
  } else if (body) {
    options.headers = { "Content-Type": "application/json" };
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  const result = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw Object.assign(new Error(), {
      code: result.error,
      requestId: response.headers.get("X-Request-ID"),
      status: response.status,
    });
  }
  return result;
}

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
      try {
        const result = await post("/signin/confirm", fields);
        location.assign(result.next);
      } catch (error) {
        const message = error.code === "terms_acceptance_required"
          ? "The Terms have changed. Reopen your sign-in link to review and accept the current Terms."
          : "This sign-in link could not be used. Open the link in the browser that requested it, or request a new link.";
        showError(message, error.requestId || requestId);
        submit.disabled = false;
      }
    });
  } else {
    showError("Open the link from your email to confirm sign-in.");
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
      const message = {
        NotAllowedError: "Passkey use was cancelled or timed out.",
        InvalidStateError: "This passkey may already be registered.",
        recent_signin_required: "Sign out and sign in again before adding a passkey.",
        passkey_limit: "This account already has the maximum number of passkeys.",
      }[error.code || error.name] || "The passkey could not be used.";
      showError(message, error.requestId || requestId);
    } finally {
      button.disabled = false;
    }
  });
}
