import { expect, test } from '@playwright/test';

import { assertTestEnvironment, requireBaseUrl, vytvorKrok } from './krok';

const BASE_URL = process.env.POLARITA_E2E_BASE_URL;

const CHAPTER = {
  id: '03-elektro-wms',
  title: 'Výdej materiálu z Elektro WMS (MAIN-101)',
};

const krok = vytvorKrok(CHAPTER);

test.describe(CHAPTER.title, () => {
  test.beforeAll(() => {
    requireBaseUrl(BASE_URL);
  });

  test('Kontrola stavu centrálního skladu MAIN-101 a příprava výdeje', async ({ page }) => {
    const validatedUrl = requireBaseUrl(BASE_URL);
    await page.goto(new URL('/wms/MAIN-101', validatedUrl).toString());
    await assertTestEnvironment(page);

    await expect(page.getByRole('heading', { name: /MAIN-101|Elektro WMS/i })).toBeVisible();
    await krok(page, 'Ve skladu MAIN-101 ověřte dostupné množství položky a připravte výdejku pro zakázku.');
  });
});
