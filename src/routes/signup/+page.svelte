<script lang="ts">
  import type { PageProps } from './$types';

  let { data, form }: PageProps = $props();
</script>

<svelte:head>
  <title>Sign up · {data.appName}</title>
  {#if data.termsVersion}<meta name="robots" content="noindex" />{/if}
</svelte:head>

<h1>Sign up</h1>
<p>Read the <a href="/legal/terms">Terms of Service</a> and <a href="/legal/privacy">Privacy Policy</a>.</p>

{#if data.termsVersion}
  <p>Synthetic sign-up preview</p>
  {#if form?.acceptance}
    <p>Terms accepted at <time datetime={form.acceptance.acceptedAt}>{form.acceptance.acceptedAt}</time>.</p>
  {:else}
    {#if form?.message}
      <p role="alert">{form.message} Request ID <code data-request-id></code></p>
    {/if}
    <form method="post">
      <input type="hidden" name="termsVersion" value={data.termsVersion} />
      <div>
        <input type="checkbox" id="accept-terms" name="acceptTerms" value="yes" required />
        <label for="accept-terms">I accept the Terms of Service (required)</label>
      </div>
      <button type="submit">Continue</button>
    </form>
  {/if}
{:else}
  <p>Account creation is currently unavailable.</p>
{/if}

<style>
  a {
    color: var(--suite-color-accent);
  }

  form {
    display: grid;
    justify-items: start;
    gap: var(--suite-space-2);
  }

  button {
    font: inherit;
    min-block-size: 2.75rem;
  }

  label {
    display: inline-block;
    padding-block: 0.375rem;
  }
</style>
