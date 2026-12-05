/// <reference types="@cloudflare/workers-types" />
import { env } from 'cloudflare:workers';
import type { Handle } from '@sveltejs/kit/hooks';

export const handle: Handle = ({ event, resolve }) => {
  event.locals.env = env;
  return resolve(event);
};
