/// <reference types="@cloudflare/workers-types" />
import { env } from 'cloudflare:workers';
import type { Handle, HandleServerError } from '@sveltejs/kit/hooks';

export const handle: Handle = ({ event, resolve }) => {
  event.locals.env = env;
  return resolve(event);
};

// The outer Worker records the failure by request ID. The default SvelteKit
// hook can log exception messages and attach the inbound URL to the entry.
export const handleError: HandleServerError = () => {};
