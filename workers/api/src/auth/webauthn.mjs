import {
  generateAuthenticationOptions,
  generateRegistrationOptions,
  verifyAuthenticationResponse,
  verifyRegistrationResponse,
} from "@simplewebauthn/server";

import { isoBase64URL } from "@simplewebauthn/server/helpers";

export async function registrationOptions(rpID, rpName, sub, email, excluded) {
  return JSON.stringify(await generateRegistrationOptions({
    rpID,
    rpName,
    userID: isoBase64URL.toBuffer(sub),
    userName: email,
    attestationType: "none",
    excludeCredentials: JSON.parse(excluded).map((id) => ({ id })),
    authenticatorSelection: { residentKey: "required", userVerification: "required" },
  }));
}

export async function authenticationOptions(rpID) {
  return JSON.stringify(await generateAuthenticationOptions({
    rpID,
    allowCredentials: [],
    userVerification: "required",
  }));
}

export async function verifyRegistration(origin, rpID, challenge, json) {
  const response = JSON.parse(json);
  try {
    const result = await verifyRegistrationResponse({
      response,
      expectedOrigin: origin,
      expectedRPID: rpID,
      expectedChallenge: challenge,
      requireUserVerification: true,
    });
    if (result.verified) {
      const { id, publicKey, counter } = result.registrationInfo.credential;
      return JSON.stringify({ id, public_key: isoBase64URL.fromBuffer(publicKey), counter });
    }
  } catch {
    // Invalid credential data is never included in an error or log.
  }
  return null;
}

export async function verifyAuthentication(origin, rpID, challenge, json, id, key, counter) {
  const response = JSON.parse(json);
  try {
    const result = await verifyAuthenticationResponse({
      response,
      expectedOrigin: origin,
      expectedRPID: rpID,
      expectedChallenge: challenge,
      requireUserVerification: true,
      credential: { id, publicKey: isoBase64URL.toBuffer(key), counter },
    });
    if (result.verified) return String(result.authenticationInfo.newCounter);
  } catch {
    // Invalid credential data is never included in an error or log.
  }
  return null;
}
