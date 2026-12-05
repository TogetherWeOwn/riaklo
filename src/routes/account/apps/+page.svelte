<script lang="ts">
  import { suiteLauncherV1 } from '$lib/Shell.svelte';
  import type { PageProps } from './$types';

  let { data }: PageProps = $props();
</script>

<svelte:head>
  <title>Apps · {data.appName}</title>
</svelte:head>

<h1>Apps</h1>
{@render suiteLauncherV1(data.launcher)}
