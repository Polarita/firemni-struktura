import { expect, test } from '@playwright/test';

import { assertTestEnvironment, requireBaseUrl, vytvorKrok } from './krok';

const BASE_URL = process.env.POLARITA_E2E_BASE_URL;
const TEST_ISDS_ENDPOINT = 'https://czebox.cz/DS/dz';
const SYNTHETIC_TEST_RECIPIENT_BOX = 'tst0001';
const SYNTHETIC_SUBJECT = 'Syntetické testovací podání POL-2099-00001';

const CHAPTER = {
  id: '06-podatelna-isds-czebox',
  title: 'Podání datové zprávy ISDS v Podatelně (czebox.cz)',
};

const krok = vytvorKrok(CHAPTER);

test.describe(CHAPTER.title, () => {
  test.beforeAll(() => {
    requireBaseUrl(BASE_URL);
  });

  test('Odeslání syntetické datové zprávy ISDS výhradně přes czebox.cz', async ({ page }) => {
    const validatedUrl = requireBaseUrl(BASE_URL);
    await page.goto(new URL('/podatelna/isds', validatedUrl).toString());
    await assertTestEnvironment(page);

    await expect(page.getByRole('heading', { name: /Podatelna|ISDS/i })).toBeVisible();
    await expect(page.getByTestId('isds-endpoint')).toContainText('czebox.cz');
    await krok(page, `Podatelna v testovacím režimu odesílá výhradně na testovací endpoint ${TEST_ISDS_ENDPOINT}.`);

    await page.getByLabel(/ID datové schránky příjemce/i).fill(SYNTHETIC_TEST_RECIPIENT_BOX);
    await page.getByLabel(/Věc|Předmět zprávy/i).fill(SYNTHETIC_SUBJECT);
    await page.getByRole('button', { name: /Odeslat testovací zprávu|Podat do ISDS/i }).click();

    await expect(page.getByTestId('isds-dispatch-status')).toContainText(/PODÁNO|ODESLÁNO/i);
    await expect(page.getByTestId('isds-dispatch-log')).toContainText(SYNTHETIC_SUBJECT);
    await expect(page.getByTestId('isds-dispatch-log')).toContainText('czebox.cz');
    await krok(page, `Po odeslání syntetické zprávy přes ${TEST_ISDS_ENDPOINT} zkontrolujte potvrzení podání v přehledu podatelny.`);
  });
});
