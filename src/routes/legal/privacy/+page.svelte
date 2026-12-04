<script lang="ts">
  import LegalDocument from '$lib/LegalDocument.svelte';
  import type { PageProps } from './$types';

  let { data }: PageProps = $props();
</script>

<svelte:head>
  <title>{data.appName} Privacy Policy</title>
  {#if data.preview}<meta name="robots" content="noindex" />{/if}
</svelte:head>

<LegalDocument {...data} />
