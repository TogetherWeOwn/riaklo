<script lang="ts">
  import type { PageProps } from './$types';

  let { data, form }: PageProps = $props();
</script>

<svelte:head><title>Report a problem</title></svelte:head>

<h1>Report a problem</h1>
{#if data.enabled}
  <p>Copy the request ID shown with the error. All fields are required.</p>
  {#if form?.message}
    <!-- svelte-ignore a11y_autofocus (focus the error summary after a failed submission) -->
    <p id="report-error" role="alert" tabindex="-1" autofocus>{form.message} Request ID <code data-request-id></code></p>
  {/if}
  <form method="post" action="/support/report" data-sveltekit-reload aria-describedby={form?.message ? 'report-error' : undefined}>
    <label for="reply-address">Reply email address</label>
    <input id="reply-address" name="replyAddress" type="email" autocomplete="email" maxlength="254" required />
    <label for="request-id">Request ID</label>
    <input id="request-id" name="requestId" autocapitalize="none" spellcheck="false"
      aria-describedby="request-id-help" maxlength="36"
      pattern={'[0-9A-Fa-f]{32}|[0-9A-Fa-f]{8}(-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}'} required />
    <p id="request-id-help">Include any dashes shown in the request ID.</p>
    <label for="incident-time">Time of the problem (UTC)</label>
    <input id="incident-time" name="incidentTime" type="datetime-local" required />
    <label for="description">What happened?</label>
    <p id="description-help">Use up to 500 characters. Leave out passwords, sign-in links, document or sheet titles, and private content.</p>
    <textarea id="description" name="description" aria-describedby="description-help" maxlength="500" rows="4" required></textarea>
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
