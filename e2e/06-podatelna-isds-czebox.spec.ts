import { expect, test } from '@playwright/test';

import { assertTestEnvironment, requireBaseUrl, vytvorKrok } from './krok';

const BASE_URL = process.env.POLARITA_E2E_BASE_URL;
const TEST_ISDS_ENDPOINT = 'https://czebox.cz/DS/dz';

const CHAPTER = {
  id: '06-podatelna-isds-czebox',
  title: 'Podání datové zprávy ISDS v Podatelně (czebox.cz)',
};

const krok = vytvorKrok(CHAPTER);

test.describe(CHAPTER.title, () => {
  test.beforeAll(() => {
    requireBaseUrl(BASE_URL);
  });

  test('Ověření testovacího napojení Podatelny ISDS na czebox.cz', async ({ page }) => {
    const validatedUrl = requireBaseUrl(BASE_URL);
    await page.goto(new URL('/podatelna/isds', validatedUrl).toString());
    await assertTestEnvironment(page);

    await expect(page.getByRole('heading', { name: /Podatelna|ISDS/i })).toBeVisible();
    await expect(page.getByTestId('isds-endpoint')).toContainText('czebox.cz');
    await krok(page, `Podatelna v testovacím režimu odesílá výhradně na testovací endpoint ${TEST_ISDS_ENDPOINT}.`);
  });
});
