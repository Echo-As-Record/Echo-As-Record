// Compatibility CLI. Source-owned exporter and tests live with LibreChat collection.
import { pathToFileURL } from 'node:url';
import { main } from '../modules/collection/librechat/scripts/librechat_export.mjs';

export * from '../modules/collection/librechat/scripts/librechat_export.mjs';

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  process.exitCode = await main(process.argv.slice(2));
}
