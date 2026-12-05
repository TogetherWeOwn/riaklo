<script lang="ts">
  import LegalDocument from '#lib/LegalDocument.svelte';
  import type { PageProps } from './$types';

  let { data }: PageProps = $props();
</script>

<svelte:head>
  <title>{data.appName} Terms of Service</title>
  {#if data.preview}<meta name="robots" content="noindex" />{/if}
</svelte:head>

<LegalDocument {...data} />
