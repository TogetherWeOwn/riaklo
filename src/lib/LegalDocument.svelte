<script lang="ts">
  let { html, preview }: { html: string; preview: boolean } = $props();
</script>

{#if preview}
  <p>Draft preview with synthetic configuration</p>
{/if}

<article class="legal">
  {@html html}
</article>

<style>
  .legal {
    max-inline-size: 75ch;
    overflow-wrap: anywhere;
  }

  .legal :global(a) {
    color: var(--suite-color-accent);
  }

  .legal :global(table) {
    border-collapse: collapse;
  }

  .legal :global(th),
  .legal :global(td) {
    border: 1px solid var(--suite-color-border);
    padding: var(--suite-space-1);
    text-align: start;
    vertical-align: top;
  }
</style>
