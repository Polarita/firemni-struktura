import { expect, test } from '@playwright/test';

import { assertTestEnvironment, requireBaseUrl, vytvorKrok } from './krok';

const BASE_URL = process.env.POLARITA_E2E_BASE_URL;
const SYNTHETIC_FILE_NO = 'POL-2099-00001';
const SYNTHETIC_ENTRY_TEXT = 'Syntetický denní záznam: montáž a kontrola rozváděče pro spis POL-2099-00001.';

const CHAPTER = {
  id: '04-stavebni-denik',
  title: 'Zápis a podpis v Elektronickém stavebním deníku',
};

const krok = vytvorKrok(CHAPTER);

test.describe(CHAPTER.title, () => {
  test.beforeAll(() => {
    requireBaseUrl(BASE_URL);
  });

  test('Vložení denního záznamu, uložení a podpis v Elektronickém stavebním deníku', async ({ page }) => {
    const validatedUrl = requireBaseUrl(BASE_URL);
    await page.goto(new URL(`/stavebni-denik/${SYNTHETIC_FILE_NO}`, validatedUrl).toString());
    await assertTestEnvironment(page);

    await expect(page.getByRole('heading', { name: /Stavební deník/i })).toBeVisible();
    await expect(page.getByTestId('diary-case-id')).toContainText(SYNTHETIC_FILE_NO);

    await page.getByLabel(/Počasí|Podmínky na stavbě/i).fill('Jasno, 18 °C, bez srážek');
    await page.getByLabel(/Počet pracovníků/i).fill('2');
    await page.getByLabel(/Popis provedených prací|Denní záznam/i).fill(SYNTHETIC_ENTRY_TEXT);
    await page.getByRole('button', { name: /Uložit záznam/i }).click();

    const persistedEntry = page.getByTestId('diary-entries').locator('[data-testid="diary-entry"]').first();
    await expect(persistedEntry).toContainText(SYNTHETIC_ENTRY_TEXT);
    await expect(persistedEntry).toContainText(SYNTHETIC_FILE_NO);
    await krok(page, 'Zapište a uložte denní záznam do Elektronického stavebního deníku a ověřte, že se objevil v přehledu uložených záznamů.');

    await page.getByRole('button', { name: /Náhled podpisu|Podepsat záznam/i }).first().click();
    await expect(page.getByTestId('diary-signature-block')).toContainText(/K PODPISU|PODEPSÁNO|DRAFT/i);
    await krok(page, 'Otevřete podpisový blok uloženého záznamu a ověřte připravenost elektronického podpisu.');
  });
});
