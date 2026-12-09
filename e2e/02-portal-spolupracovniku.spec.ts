import { expect, test } from '@playwright/test';

import { assertTestEnvironment, requireBaseUrl, vytvorKrok } from './krok';

const BASE_URL = process.env.POLARITA_E2E_BASE_URL;
const SYNTHETIC_PARTNER_EMAIL = 'partner-sub@example.test';

const CHAPTER = {
  id: '02-portal-spolupracovniku',
  title: 'Portál spolupracovníků (portal-spolupracovniku) — zakázka SUB',
};

const krok = vytvorKrok(CHAPTER);

test.describe(CHAPTER.title, () => {
  test.beforeAll(() => {
    requireBaseUrl(BASE_URL);
  });

  test('Zobrazení přidělené zakázky SUB v Portálu spolupracovníků', async ({ page }) => {
    const validatedUrl = requireBaseUrl(BASE_URL);
    await page.goto(new URL('/portal-spolupracovniku', validatedUrl).toString());
    await assertTestEnvironment(page);

    await expect(page.getByRole('heading', { name: /Portál spolupracovníků|Zakázky SUB/i })).toBeVisible();
    await krok(page, `V Portálu spolupracovníků zobrazíte pouze přidělené zakázky SUB účtu ${SYNTHETIC_PARTNER_EMAIL}.`);
  });
});
