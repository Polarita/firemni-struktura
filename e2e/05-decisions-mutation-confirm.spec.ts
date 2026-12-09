import { expect, test } from '@playwright/test';

import { assertTestEnvironment, requireBaseUrl, vytvorKrok } from './krok';

const BASE_URL = process.env.POLARITA_E2E_BASE_URL;

const CHAPTER = {
  id: '05-decisions-mutation-confirm',
  title: 'Schválení mutation_confirm ve frontě Decisions',
};

const krok = vytvorKrok(CHAPTER);

test.describe(CHAPTER.title, () => {
  test.beforeAll(() => {
    requireBaseUrl(BASE_URL);
  });

  test('Zobrazení čekajících návrhů mutation_confirm ve frontě Decisions', async ({ page }) => {
    const validatedUrl = requireBaseUrl(BASE_URL);
    await page.goto(new URL('/decisions', validatedUrl).toString());
    await assertTestEnvironment(page);

    await expect(page.getByRole('heading', { name: /Decisions|Schvalovací fronta/i })).toBeVisible();
    await krok(page, 'Ve frontě Decisions zkontrolujte čekající návrhy s příznakem mutation_confirm určené ke schválení 1001.');
  });
});
