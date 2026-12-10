import { expect, test } from '@playwright/test';

import { assertTestEnvironment, requireBaseUrl, vytvorKrok } from './krok';

const BASE_URL = process.env.POLARITA_E2E_BASE_URL;
const SYNTHETIC_PARTNER_EMAIL = 'partner-sub@example.test';
const SYNTHETIC_SUB_ORDER = 'SUB-2099-00001';

const CHAPTER = {
  id: '02-portal-spolupracovniku',
  title: 'Portál spolupracovníků (portal-spolupracovniku) — zakázka SUB',
};

const krok = vytvorKrok(CHAPTER);

test.describe(CHAPTER.title, () => {
  test.beforeAll(() => {
    requireBaseUrl(BASE_URL);
  });

  test('Převzetí přidělené zakázky SUB a potvrzení podkladů v Portálu spolupracovníků', async ({ page }) => {
    const validatedUrl = requireBaseUrl(BASE_URL);
    await page.goto(new URL('/portal-spolupracovniku', validatedUrl).toString());
    await assertTestEnvironment(page);

    await expect(page.getByRole('heading', { name: /Portál spolupracovníků|Zakázky SUB/i })).toBeVisible();
    await expect(page.getByTestId('sub-partner-account')).toContainText(SYNTHETIC_PARTNER_EMAIL);
    await krok(page, `V Portálu spolupracovníků zobrazíte pouze přidělené zakázky SUB účtu ${SYNTHETIC_PARTNER_EMAIL}.`);

    await page.getByRole('link', { name: new RegExp(SYNTHETIC_SUB_ORDER) }).first().click();
    await expect(page.getByTestId('sub-order-code')).toContainText(SYNTHETIC_SUB_ORDER);

    await page.getByLabel(/Poznámka k převzetí/i).fill('Syntetické potvrzení převzetí podkladů zakázky SUB.');
    await page.getByRole('button', { name: /Potvrdit převzetí/i }).click();

    await expect(page.getByTestId('sub-order-status')).toContainText(/PŘEVZATO|POTVRZENO/i);
    await krok(page, `Otevřete zakázku ${SYNTHETIC_SUB_ORDER}, potvrďte převzetí podkladů a zkontrolujte změnu stavu na PŘEVZATO.`);
  });
});
