const { test, expect } = require('@playwright/test');

async function openPlanetDb(page, planets, copyState) {
  const api = {
    '/api/characters': { configured: true, logged_in: true, characters: [] },
    '/api/features': { features: [
      { key: 'planet_db', state: 'public' }, { key: 'planet_db_copy', state: copyState },
    ] },
    '/api/constellations': { constellations: [...new Set(planets.map(p => p.constellation))] },
    '/api/planets': { planets },
  };
  await page.route('**/api/**', route =>
    route.fulfill({ json: api[new URL(route.request().url()).pathname] || {} }));
  await page.goto('/planet-db');
}

test('Planet DB sorts the full constellation results by resource density', async ({ page }) => {
  const planet = (system, planetNum, density, constellation = 'Orion') => ({
    system, planet_num: planetNum, planet_type: 'Barren', constellation, base_metals: density,
  });
  const planets = [
    ...Array.from({ length: 205 }, (_, i) => planet(`A-${i}`, 10, 40)),
    { ...planet('Bottom', 1, 0), measured: { base_metals: { pct: 180, n: 1 } } },
    planet('High', 2, 100),
    planet('Low', 11, 9),
    planet('Elsewhere', 3, 200, 'Pegasus'),
  ];
  await openPlanetDb(page, planets, 'admin');

  const search = page.locator('#planetSearch');
  const count = page.locator('#planetSearchCount');
  const table = page.locator('.pp-planet-table');
  const rows = table.locator('tbody tr');
  const firstSystem = rows.first().locator('td').first();
  const sorted = table.locator('th[aria-sort]');
  const resource = table.getByRole('button', { name: 'Base Metals' });

  await search.fill('Orion');
  await expect(count).toHaveText('208 of 209');
  await expect(page.locator('#planetCopyView')).toBeHidden();
  await expect(page.locator('#planetSearchHint')).toBeHidden();
  await expect(firstSystem).toHaveText('A-0');
  await expect(rows).toHaveCount(200);
  await resource.click();
  await expect(firstSystem).toHaveText('High');
  await expect(sorted).toHaveAttribute('aria-sort', 'descending');
  await expect(resource).toBeFocused();

  await page.keyboard.press('Enter');
  await expect(firstSystem).toHaveText('Low');
  await expect(sorted).toHaveAttribute('aria-sort', 'ascending');
  await table.locator('..').evaluate(wrap => { wrap.scrollTop = wrap.scrollHeight; });
  await expect(rows).toHaveCount(208);
  await expect(rows.last()).toContainText('Bottom');
  await expect(rows.last()).toContainText('⚡180');

  await search.fill('Pegasus');
  await expect(firstSystem).toHaveText('Elsewhere');
  await expect(sorted).toHaveAttribute('aria-sort', 'ascending');
  await search.fill('Orion Barren');
  await expect(firstSystem).toHaveText('Low');
  await table.getByRole('button', { name: 'Planet', exact: true }).click();
  await expect(firstSystem).toHaveText('Bottom');
  await expect(rows.nth(1)).toContainText('High');
});

test('Copy current view includes both constellations in sort order before scrolling', async ({ page }) => {
  const planet = (system, constellation, density) => ({
    system, planet_num: 2, planet_type: 'Barren', constellation, base_metals: density,
  });
  const planets = [
    ...Array.from({ length: 201 }, (_, i) => planet('A-' + i, 'Orion', 40)),
    { ...planet('Last', 'Big Dipper', 0), measured: { base_metals: { pct: 80, n: 1 } } },
    { ...planet('First', 'Big Dipper', 100), measured: { base_metals: { pct: 90, n: 2 } } },
    { ...planet('Orion', 'Orion East', 200), noble_gas: 75 },
  ];
  await page.addInitScript(() => {
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText: async text => { window.copied = text; } },
    });
  });
  await openPlanetDb(page, planets, 'public');
  const copy = page.getByRole('button', { name: 'Copy current view' });
  await expect(copy).toBeEnabled();
  const search = page.locator('#planetSearch');
  await search.fill('orion, Big Dipper, Orion');
  await expect(page.locator('#planetSearchCount')).toHaveText('203 of 204');
  await page.getByRole('button', { name: 'Base Metals' }).click();
  await expect(page.locator('.pp-planet-table tbody tr')).toHaveCount(200);
  await copy.click();
  await expect(page.locator('#toastHost')).toContainText('Copied 203 planets');
  expect(await page.evaluate(() => window.copied.split('\n'))).toEqual([
    'System\tPlanet\tType\tConstellation\tBase Metals',
    'First\t2\tBarren\tBig Dipper\t100 ⚡90',
    ...Array.from({ length: 201 }, (_, i) => 'A-' + i + '\t2\tBarren\tOrion\t40'),
    'Last\t2\tBarren\tBig Dipper\t⚡80',
  ]);

  await search.fill('No matches');
  await expect(copy).toBeDisabled();
  await expect(page.locator('#planetDbContent')).toContainText('No planets match');
  await search.fill('First Barren');
  await expect(copy).toBeEnabled();
  await copy.click();
  expect(await page.evaluate(() => window.copied.split('\n'))).toHaveLength(2);
});

test('Planet DB clipboard fallback protects spreadsheet cells and reports failure', async ({ page }) => {
  await openPlanetDb(page, [
    { system: '=1+2', planet_num: 1, planet_type: 'Ice', constellation: 'A\tB', noble_gas: 30 },
    { system: 'Other', planet_num: 2, planet_type: 'Ice', constellation: 'C', base_metals: 10 },
  ], 'public');
  await page.evaluate(() => {
    Object.defineProperty(navigator, 'clipboard', { value: undefined });
    document.execCommand = command => {
      if (command !== 'copy') return false;
      window.copied = document.activeElement.value;
      return true;
    };
  });
  const copy = page.getByRole('button', { name: 'Copy current view' });
  await copy.click();
  expect(await page.evaluate(() => window.copied.split('\n').slice(1))).toEqual([
    "'=1+2\t1\tIce\tA B\t\t30",
    'Other\t2\tIce\tC\t10\t',
  ]);
  await page.locator('.toast-success').click();
  await page.evaluate(() => { document.execCommand = () => false; });
  await copy.click();
  await expect(page.locator('.toast-error')).toContainText('Could not copy');
  await expect(page.locator('.toast-success')).toHaveCount(0);
});
