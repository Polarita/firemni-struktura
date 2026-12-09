import { expect, test } from '@playwright/test';

import { assertTestEnvironment, requireBaseUrl, vytvorKrok } from './krok';

const BASE_URL = process.env.POLARITA_E2E_BASE_URL;
const SYNTHETIC_FILE_NO = 'POL-2099-00001';

const CHAPTER = {
  id: '01-karta-spisu',
  title: '360° Karta spisu — otevření spisu a práce s tlačítkem „Pracuj“',
};

const krok = vytvorKrok(CHAPTER);

test.describe(CHAPTER.title, () => {
  test.beforeAll(() => {
    requireBaseUrl(BASE_URL);
  });

  test('Otevření syntetického spisu a vytvoření konceptu DRAFT tlačítkem Pracuj', async ({ page }) => {
    const validatedUrl = requireBaseUrl(BASE_URL);
    await page.goto(new URL('/spisy', validatedUrl).toString());
    await assertTestEnvironment(page);

    await expect(page.getByRole('heading', { name: /Přehled spisů|Spisy/i })).toBeVisible();
    await krok(page, 'Otevřete přehled spisů a vyhledejte syntetický spis POL-2099-00001.');

    await page.getByRole('link', { name: new RegExp(SYNTHETIC_FILE_NO) }).first().click();
    await expect(page.getByRole('heading', { name: new RegExp(SYNTHETIC_FILE_NO) })).toBeVisible();
    await krok(page, 'Na 360° Kartě spisu zkontrolujte záhlaví objektu, lhůty a dostupné úkony.');

    await page.getByRole('button', { name: 'Pracuj' }).click();
    await expect(page.getByTestId('draft-status')).toContainText('DRAFT');
    await krok(page, 'Tlačítko Pracuj připraví pouze koncept DRAFT; nic se neodesílá bez potvrzení v Decisions.');
  });
});
