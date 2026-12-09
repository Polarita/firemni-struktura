import { expect, test } from '@playwright/test';

import { assertTestEnvironment, requireBaseUrl, vytvorKrok } from './krok';

const BASE_URL = process.env.POLARITA_E2E_BASE_URL;
const SYNTHETIC_FILE_NO = 'POL-2099-00001';

const CHAPTER = {
  id: '04-stavebni-denik',
  title: 'Zápis a podpis v Elektronickém stavebním deníku',
};

const krok = vytvorKrok(CHAPTER);

test.describe(CHAPTER.title, () => {
  test.beforeAll(() => {
    requireBaseUrl(BASE_URL);
  });

  test('Zápis a náhled podpisu v Elektronickém stavebním deníku', async ({ page }) => {
    const validatedUrl = requireBaseUrl(BASE_URL);
    await page.goto(new URL(`/stavebni-denik/${SYNTHETIC_FILE_NO}`, validatedUrl).toString());
    await assertTestEnvironment(page);

    await expect(page.getByRole('heading', { name: /Stavební deník/i })).toBeVisible();
    await krok(page, 'Zapište denní záznam do Elektronického stavebního deníku a ověřte náhled podpisového bloku.');
  });
});
