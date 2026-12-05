set -e
cp -r /src/frontend/. /work
cd /work
npm ci --no-audit --no-fund
npx eslint src/
npx tsc --noEmit
npm run test
npm run build
