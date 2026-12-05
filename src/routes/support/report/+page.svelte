<script lang="ts">
  import type { PageProps } from './$types';

  let { data, form }: PageProps = $props();
  const fields = [
    ['replyAddress', 'reply-address'],
    ['requestId', 'request-id'],
    ['incidentTime', 'incident-time'],
    ['description', 'description']
  ] as const;
</script>

<svelte:head><title>{form?.acknowledgement ? 'Report received' : 'Report a problem'}</title></svelte:head>

<h1>{form?.acknowledgement ? 'Report received' : 'Report a problem'}</h1>
{#if form?.acknowledgement}
  <p>Request ID <code>{form.acknowledgement.requestId}</code></p>
  <p>Expect a first reply within four business hours at the email address you provided.</p>
{:else if data.enabled}
  <p>Copy the request ID shown with the error. All fields are required.</p>
  {#if form?.message}
    <!-- svelte-ignore a11y_autofocus (focus the error summary after a failed submission) -->
    <div id="report-error" role="alert" tabindex="-1" autofocus>
      <p>{form.message} Request ID <code data-request-id></code></p>
      {#if form.errors}
        <ul>
          {#each fields as [name, id] (id)}
            {#if form.errors[name]}
              <li><a id={`${id}-error`} href={`#${id}`}>{form.errors[name]}</a></li>
            {/if}
          {/each}
        </ul>
      {/if}
    </div>
  {/if}
  <form method="post" action="/support/report" data-sveltekit-reload>
    <label for="reply-address">Reply email address</label>
    <input id="reply-address" name="replyAddress" type="email" autocomplete="email" maxlength="254" required
      value={form?.values?.replyAddress} aria-invalid={form?.errors?.replyAddress ? 'true' : undefined}
      aria-describedby={form?.errors?.replyAddress ? 'reply-address-error' : undefined} />
    <label for="request-id">Request ID</label>
    <input id="request-id" name="requestId" autocorrect="off" autocapitalize="none" spellcheck="false"
      value={form?.values?.requestId} aria-invalid={form?.errors?.requestId ? 'true' : undefined}
      aria-describedby={form?.errors?.requestId ? 'request-id-help request-id-error' : 'request-id-help'} maxlength="36"
      pattern={'[0-9A-Fa-f]{32}|[0-9A-Fa-f]{8}(-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}'} required />
    <p id="request-id-help">Include any dashes shown in the request ID.</p>
    <label for="incident-time">Time of the problem (UTC)</label>
    <input id="incident-time" name="incidentTime" type="datetime-local" required
      value={form?.values?.incidentTime} aria-invalid={form?.errors?.incidentTime ? 'true' : undefined}
      aria-describedby={form?.errors?.incidentTime ? 'incident-time-error' : undefined} />
    <label for="description">What happened?</label>
    <p id="description-help">Use up to 500 characters. Leave out passwords, sign-in links, document or sheet titles, and private content.</p>
    <textarea id="description" name="description" value={form?.values?.description}
      aria-invalid={form?.errors?.description ? 'true' : undefined}
      aria-describedby={form?.errors?.description ? 'description-help description-error' : 'description-help'}
      maxlength="500" rows="4" required></textarea>
    <button type="submit">Send report</button>
  </form>
{:else}
  <p>Reports are currently closed. Save the request ID and time of the problem.</p>
{/if}

<style>
  form {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    max-inline-size: 32rem;
    gap: 0.5rem;
  }

  label:not(:first-child) {
    margin-block-start: 0.75rem;
  }

  form p {
    margin: 0;
  }

  input, textarea, button {
    font: inherit;
    font-size: max(1rem, 1em);
    padding: 0.5rem;
    min-block-size: 3rem;
    box-sizing: border-box;
    min-inline-size: 0;
    max-inline-size: 100%;
    color: var(--suite-color-text);
    background: var(--suite-color-surface);
    border: 1px solid var(--suite-color-control-border);
    border-radius: 0.375rem;
  }

  button {
    justify-self: start;
    margin-block-start: 0.75rem;
  }
</style>
