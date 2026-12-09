const { test, expect } = require('@playwright/test');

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
  const api = {
    '/api/characters': { configured: true, logged_in: true, characters: [] },
    '/api/features': { features: [{ key: 'planet_db', state: 'public' }] },
    '/api/constellations': { constellations: ['Orion', 'Pegasus'] },
    '/api/planets': { planets },
  };
  await page.route('**/api/**', route =>
    route.fulfill({ json: api[new URL(route.request().url()).pathname] || {} }));
  await page.goto('/planet-db');

  const search = page.locator('#planetSearch');
  const count = page.locator('#planetSearchCount');
  const table = page.locator('.pp-planet-table');
  const rows = table.locator('tbody tr');
  const firstSystem = rows.first().locator('td').first();
  const sorted = table.locator('th[aria-sort]');
  const resource = table.getByRole('button', { name: 'Base Metals' });

  await search.fill('Orion');
  await expect(count).toHaveText('208 of 209');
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
