<script lang="ts">
  import { page } from '$app/state';

  const title = $derived(page.status === 404 ? 'Page not found' : 'Request failed');
</script>

<svelte:head>
  <title>{title}</title>
</svelte:head>

<h1>{title}</h1>
<p>Request ID <code data-request-id></code></p>
<p><a href="/">Return home</a></p>

<style>
  a {
    color: var(--suite-color-accent);
  }
</style>
