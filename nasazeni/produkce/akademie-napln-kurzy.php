<?php
/**
 * Idempotentni provisioning kurzu Elektro Akademie Polarita pro Moodle 5.3.1.
 *
 * Spousteni v kontejneru Akademie jako www-data:
 *   php8.4 /etc/polarita-akademie/akademie-napln-kurzy.php /etc/polarita-akademie/akademie-kurzy-data.json
 */

if (PHP_SAPI !== 'cli') {
    fwrite(STDERR, "Tento skript lze spoustet pouze z CLI.\n");
    exit(1);
}

$jsonPath = $argv[1] ?? '/etc/polarita-akademie/akademie-kurzy-data.json';
if (!is_file($jsonPath) || !is_readable($jsonPath)) {
    fwrite(STDERR, "Soubor s daty kurzu neexistuje nebo neni citelny: {$jsonPath}\n");
    exit(1);
}

$payload = json_decode((string)file_get_contents($jsonPath), true, 512, JSON_THROW_ON_ERROR);
if (!isset($payload['question_categories'], $payload['courses'])
        || !is_array($payload['question_categories'])
        || !is_array($payload['courses'])) {
    fwrite(STDERR, "Neplatna struktura JSON souboru: chybi question_categories nebo courses.\n");
    exit(1);
}

define('CLI_SCRIPT', true);
require '/opt/polarita-akademie/current/config.php';
require_once $CFG->dirroot . '/course/lib.php';
require_once $CFG->dirroot . '/course/modlib.php';
require_once $CFG->libdir . '/gradelib.php';
require_once $CFG->libdir . '/questionlib.php';
require_once $CFG->dirroot . '/question/engine/bank.php';
require_once $CFG->libdir . '/resourcelib.php';
require_once $CFG->libdir . '/completionlib.php';
require_once $CFG->dirroot . '/calendar/lib.php';
require_once $CFG->dirroot . '/mod/quiz/lib.php';
require_once $CFG->dirroot . '/mod/quiz/locallib.php';
require_once $CFG->dirroot . '/mod/offlinequiz/lib.php';
require_once $CFG->dirroot . '/mod/offlinequiz/locallib.php';
require_once $CFG->dirroot . '/mod/offlinequiz/pdflib.php';

use mod_customcert\service\element_factory;
use mod_customcert\service\element_layout;
use mod_customcert\service\element_repository;
use mod_customcert\service\page_repository;
use mod_customcert\service\persistence_helper;

/**
 * Nastavi globalni parametry Moodle, hlavni stranku a skryje cvicny testovaci kurz.
 */
function polarita_configure_site(): void {
    global $CFG, $DB;

    set_config('enablecompletion', 1);
    set_config('enableavailability', 1);
    set_config('forcelogin', 0);
    // Verejne overeni pravosti dokladu pres QR kod bez presmerovani anonymniho ctenare na prihlaseni.
    set_config('verifyallcertificates', 1, 'customcert');
    set_config('verifyany', 1, 'customcert');

    $enrolEnabled = array_values(array_filter(
        array_map('trim', explode(',', (string)($CFG->enrol_plugins_enabled ?? '')))
    ));
    foreach (['manual', 'self'] as $pluginName) {
        if (!in_array($pluginName, $enrolEnabled, true)) {
            $enrolEnabled[] = $pluginName;
        }
    }
    set_config('enrol_plugins_enabled', implode(',', $enrolEnabled));
    \core_plugin_manager::reset_caches();

    set_config('frontpage', '6');
    set_config('frontpageloggedin', '6,0');

    $siteSummary = <<<'HTML'
<div class="polarita-akademie-intro">
  <p>Vítejte ve vzdělávacím portálu <strong>Elektro Akademie Polarita</strong> společnosti <strong>Polarita s.r.o.</strong></p>
  <p>Akademie poskytuje odbornou teoretickou přípravu, online přezkoušení a podklady k prezenčním komisionálním zkouškám v těchto čtyřech programech:</p>
  <ul>
    <li><strong>Školení osob poučených v elektrotechnice</strong> (<code>AKAD-POUCENA</code>) – 100 % online vstupní i periodické školení bezpečnosti práce a první pomoci.</li>
    <li><strong>Elektrotechnik (E2A) — online příprava + prezenční komisionální přezkoušení</strong> (<code>AKAD-E2A-ELEKTRO</code>) – online studium a test + prezenční zkouška před 3člennou komisí.</li>
    <li><strong>Vedoucí elektrotechnik (E2A) — online příprava + prezenční komisionální přezkoušení</strong> (<code>AKAD-E2A-VEDOUCI</code>) – online příprava pro řízení činností a provozu EZ + prezenční zkouška před komisí.</li>
    <li><strong>Zkušební trenažér revizního technika (TIČR)</strong> (<code>AKAD-TRENAZER-RT</code>) – 100 % online neomezený zkušební trenažér pro přípravu ke zkoušce u TIČR.</li>
  </ul>
  <p><a class="btn btn-primary" href="https://www.polarita.cz/akademie/">Vybrat kurz</a></p>
</div>
HTML;

    $authInstructions = <<<'HTML'
<div class="polarita-login-navod">
  <h4>První návštěva Akademie Polarita?</h4>
  <p>Přístup do kurzů získáte zakoupením vybraného programu v e-shopu Polarita. Přihlašovací údaje a přímý odkaz do vašeho kurzu vám dorazí e-mailem po potvrzení úhrady.</p>
  <p><a class="btn btn-primary" href="https://www.polarita.cz/akademie/">Ještě nemám kurz – vybrat kurz</a></p>
  <hr />
  <p><small><strong>Přihlášení pro zaměstnance:</strong> Tlačítko přihlášení přes <em>Ředitelství Polarity</em> (OIDC) je určeno výhradně pro zaměstnance a lektory společnosti Polarita s.r.o. Externí účastníci kurzů se přihlašují e-mailem a heslem ve formuláři.</small></p>
  <p><small>Nedorazil vám přístupový e-mail? Kontaktujte podporu Akademie na <a href="tel:+420217217314">+420 217 217 314</a> nebo <a href="mailto:info@polarita.cz">info@polarita.cz</a> a uveďte číslo své objednávky.</small></p>
</div>
HTML;
    set_config('auth_instructions', $authInstructions);

    $site = $DB->get_record('course', ['id' => SITEID], '*', MUST_EXIST);
    $site->fullname = 'Elektro Akademie Polarita';
    $site->shortname = 'Akademie Polarita';
    $site->summary = $siteSummary;
    $site->summaryformat = FORMAT_HTML;
    $site->timemodified = time();
    $DB->update_record('course', $site);
    rebuild_course_cache((int)SITEID, true);

    $testCourse = $DB->get_record('course', ['shortname' => 'POL-TEST-AKADEMIE']);
    if ($testCourse && (int)$testCourse->visible !== 0) {
        update_course((object)[
            'id' => $testCourse->id,
            'visible' => 0,
        ]);
    }
}

/**
 * Idempotentne vytvori nebo aktualizuje kurz podle shortname a pripravi sekce.
 */
function polarita_ensure_course(array $courseData): stdClass {
    global $DB;

    $shortname = (string)$courseData['code'];
    $existing = $DB->get_record('course', ['shortname' => $shortname]);

    $record = (object)[
        'idnumber' => $shortname,
        'shortname' => $shortname,
        'fullname' => (string)$courseData['name'],
        'summary' => (string)($courseData['summary'] ?? ''),
        'summaryformat' => FORMAT_PLAIN,
        'format' => 'topics',
        'enablecompletion' => 1,
        'visible' => 1,
        'showgrades' => 1,
    ];

    if (!$existing) {
        $record->category = core_course_category::get_default()->id;
        $record->numsections = 3;
        $course = create_course($record);
    } else {
        $record->id = $existing->id;
        $record->category = $existing->category;
        update_course($record);
        $course = $DB->get_record('course', ['id' => $existing->id], '*', MUST_EXIST);
    }

    course_create_sections_if_missing($course, [0, 1, 2, 3]);
    $sectionNames = [
        1 => 'Studijní materiály',
        2 => 'Ověření znalostí',
        3 => 'Osvědčení',
    ];
    foreach ($sectionNames as $secNum => $secTitle) {
        $sec = $DB->get_record('course_sections', ['course' => $course->id, 'section' => $secNum]);
        if ($sec && (string)$sec->name !== $secTitle) {
            course_update_section($course, $sec, ['name' => $secTitle]);
        }
    }

    // Zobrazuj studentum procentni vysledky vedle bodu v prehledu znamek kurzu.
    if (function_exists('grade_set_setting')) {
        $displayRealPct = defined('GRADE_DISPLAY_TYPE_REAL_PERCENTAGE') ? GRADE_DISPLAY_TYPE_REAL_PERCENTAGE : 13;
        grade_set_setting((int)$course->id, 'displaytype', $displayRealPct);
        grade_set_setting((int)$course->id, 'report_user_showpercentage', 1);
    }

    return $course;
}

/**
 * Bezpecne nacte volitelny neveřejny registracni klic pro self-enrol z runtime prostredi.
 *
 * V repozitari ani v akademie-kurzy-data.json nesmi byt zadne pevne registracni klice.
 * Self-enrol zustava ve vychozim stavu vypnuty, pokud pri nasazeni neni explicitne predana
 * promenna POLARITA_MOODLE_ENROL_KEY_<SHORTNAME> o delce alespon 16 znaku.
 */
function polarita_resolve_runtime_self_enrol_key(string $shortname): ?string {
    $normalized = strtoupper((string)preg_replace('/[^A-Za-z0-9]+/', '_', $shortname));
    $candidates = array_values(array_unique([
        'POLARITA_MOODLE_ENROL_KEY_' . $normalized,
        'POLARITA_MOODLE_ENROL_KEY_' . strtoupper($shortname),
    ]));

    foreach ($candidates as $envName) {
        $raw = getenv($envName);
        if ($raw === false) {
            continue;
        }
        $key = trim((string)$raw);
        if ($key === '') {
            continue;
        }
        if (strlen($key) < 16) {
            throw new RuntimeException(
                "Promenna {$envName} pro self-enrol kurzu {$shortname} musi mit alespon 16 znaku."
            );
        }
        return $key;
    }

    return null;
}

/**
 * Nastavi v kurzu enrol_manual (enabled) a enrol_self (ve vychozim stavu DISABLED bez hesla).
 *
 * Zapis ucastniku probiha primarne pres enrol_manual (akademie_zapis.py po overeni uhrady).
 * Metoda enrol_self se aktivuje vyhradne pri explicitnim runtime klici (>= 16 znaku).
 */
function polarita_ensure_enrolments(stdClass $course, int $studentRoleId, ?string $runtimeSelfEnrolKey = null): void {
    global $DB;

    if ($runtimeSelfEnrolKey !== null && strlen($runtimeSelfEnrolKey) < 16) {
        throw new RuntimeException(
            "Runtime klic pro self-enrol kurzu {$course->shortname} musi mit alespon 16 znaku."
        );
    }

    $manualPlugin = enrol_get_plugin('manual');
    if (!$manualPlugin) {
        throw new RuntimeException('Chybi plugin enrol_manual.');
    }
    $manualInstance = $DB->get_record('enrol', ['courseid' => $course->id, 'enrol' => 'manual']);
    if (!$manualInstance) {
        $manualId = $manualPlugin->add_default_instance($course);
        if (!$manualId) {
            $manualPlugin->add_instance($course, [
                'status' => ENROL_INSTANCE_ENABLED,
                'roleid' => $studentRoleId,
            ]);
        }
    } elseif ((int)$manualInstance->status !== ENROL_INSTANCE_ENABLED) {
        $manualPlugin->update_status($manualInstance, ENROL_INSTANCE_ENABLED);
    }

    $selfPlugin = enrol_get_plugin('self');
    if (!$selfPlugin) {
        throw new RuntimeException('Chybi plugin enrol_self.');
    }
    $selfInstance = $DB->get_record('enrol', ['courseid' => $course->id, 'enrol' => 'self']);

    if ($runtimeSelfEnrolKey === null) {
        if ($selfInstance) {
            $update = clone $selfInstance;
            $update->status = ENROL_INSTANCE_DISABLED;
            $update->roleid = $studentRoleId;
            $update->password = '';
            $update->customint6 = 0;
            $selfPlugin->update_instance($selfInstance, $update);
            $selfPlugin->update_status($selfInstance, ENROL_INSTANCE_DISABLED);
            // Vynuluj pripadne historicky ulozene heslo i primo v tabulce enrol.
            $DB->set_field('enrol', 'password', '', ['id' => $selfInstance->id]);
            $DB->set_field('enrol', 'status', ENROL_INSTANCE_DISABLED, ['id' => $selfInstance->id]);
        }
        return;
    }

    if (!$selfInstance) {
        $selfId = $selfPlugin->add_default_instance($course);
        if (!$selfId) {
            $selfId = $selfPlugin->add_instance($course, [
                'status' => ENROL_INSTANCE_ENABLED,
                'roleid' => $studentRoleId,
                'password' => $runtimeSelfEnrolKey,
                'customint6' => 1,
            ]);
        }
        $selfInstance = $DB->get_record('enrol', ['id' => $selfId], '*', MUST_EXIST);
    }

    $update = clone $selfInstance;
    $update->status = ENROL_INSTANCE_ENABLED;
    $update->roleid = $studentRoleId;
    $update->password = $runtimeSelfEnrolKey;
    $update->customint6 = 1;
    $selfPlugin->update_instance($selfInstance, $update);
}

/**
 * Idempotentne vytvori nebo aktualizuje modul v kurzu podle cm.idnumber.
 */
function polarita_upsert_module(stdClass $course, string $type, string $idnumber, string $name, array $options = []): stdClass {
    global $DB;

    $existing = $DB->get_record('course_modules', ['course' => $course->id, 'idnumber' => $idnumber]);
    if (!$existing) {
        $data = (object)($options + [
            'course' => $course->id,
            'section' => 0,
            'visible' => 1,
            'modulename' => $type,
            'cmidnumber' => $idnumber,
            'name' => $name,
            'introeditor' => ['text' => '', 'format' => FORMAT_HTML, 'itemid' => 0],
        ]);
        $created = create_module($data);
        return get_coursemodule_from_id($type, $created->coursemodule, $course->id, false, MUST_EXIST);
    }

    $cm = get_coursemodule_from_id($type, $existing->id, $course->id, false, MUST_EXIST);
    list($cm, $context, $module, $data, $cw) = get_moduleinfo_data($cm, $course);
    foreach ($options as $field => $value) {
        $data->$field = $value;
    }
    $data->name = $name;
    $data->cmidnumber = $idnumber;
    if (!isset($options['visible'])) {
        $data->visible = $cm->visible;
    }
    update_moduleinfo($cm, $data, $course);

    return get_coursemodule_from_id($type, $cm->id, $course->id, false, MUST_EXIST);
}

/**
 * Idempotentne najde nebo vytvori modul qbank (bez zbytecneho preukladani).
 */
function polarita_ensure_qbank(stdClass $course, string $idnumber, string $name): stdClass {
    global $DB;

    $existing = $DB->get_record('course_modules', ['course' => $course->id, 'idnumber' => $idnumber]);
    if ($existing) {
        return get_coursemodule_from_id('qbank', $existing->id, $course->id, false, MUST_EXIST);
    }
    return polarita_upsert_module($course, 'qbank', $idnumber, $name, [
        'section' => 0,
        'visible' => 0,
    ]);
}

/**
 * Idempotentne naimportuje otazky ze vsech pozadovanych kategorii do kurzove mod_qbank.
 *
 * @return array{imported: int, total: int, by_category: array<string, list<array{entryid: int, questionid: int, code: string}>>}
 */
function polarita_import_questions(stdClass $bankCm, array $categoryCodes, array $categoriesByCode): array {
    global $DB;

    $bankContext = context_module::instance($bankCm->id);
    $defaultCat = question_get_default_category($bankContext->id, true);
    $imported = 0;
    $updated = 0;
    $total = 0;
    $byCategory = [];
    $categoryIds = [];

    $editor = static fn(string $html): array => ['text' => $html, 'format' => FORMAT_HTML];
    $empty = $editor('');
    $toHtml = static fn(string $plain): string => '<p>' . htmlspecialchars($plain, ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8') . '</p>';

    foreach ($categoryCodes as $catCode) {
        if (!isset($categoriesByCode[$catCode])) {
            throw new RuntimeException("Neznama kategorie otazek: {$catCode}");
        }
        $catData = $categoriesByCode[$catCode];

        $qcat = $DB->get_record('question_categories', [
            'contextid' => $bankContext->id,
            'idnumber' => $catCode,
        ]);
        if (!$qcat) {
            $qcat = (object)[
                'name' => (string)$catData['name'],
                'contextid' => $bankContext->id,
                'info' => '',
                'infoformat' => FORMAT_HTML,
                'stamp' => make_unique_id_code(),
                'parent' => $defaultCat->parent,
                'sortorder' => 999,
                'idnumber' => $catCode,
            ];
            $qcat->id = $DB->insert_record('question_categories', $qcat);
        }
        $categoryIds[$catCode] = (int)$qcat->id;

        $byCategory[$catCode] = [];
        foreach ($catData['questions'] as $q) {
            $qCode = (string)$q['code'];
            $answersEditor = [];
            $feedbacksEditor = [];
            $fractions = [];
            $expectedAnswersSig = [];
            foreach ($q['answers'] as $ans) {
                $ansHtml = $toHtml((string)$ans['text']);
                $fbHtml = $toHtml((string)($ans['feedback'] ?? ''));
                $frac = (float)$ans['fraction'];
                $answersEditor[] = $editor($ansHtml);
                $feedbacksEditor[] = $editor($fbHtml);
                $fractions[] = $frac;
                $expectedAnswersSig[] = [
                    'answer' => trim($ansHtml),
                    'feedback' => trim($fbHtml),
                    'fraction' => round($frac, 4),
                ];
            }
            $expectedQuestionHtml = $toHtml((string)$q['text']);
            $expectedName = (string)$q['name'];

            $form = (object)[
                'category' => (string)$qcat->id,
                'name' => $expectedName,
                'idnumber' => $qCode,
                'defaultmark' => 1,
                'questiontext' => $editor($expectedQuestionHtml),
                'generalfeedback' => $empty,
                'single' => 1,
                'shuffleanswers' => 1,
                'answernumbering' => 'abc',
                'answer' => $answersEditor,
                'feedback' => $feedbacksEditor,
                'fraction' => $fractions,
                'correctfeedback' => $empty,
                'partiallycorrectfeedback' => $empty,
                'incorrectfeedback' => $empty,
            ];

            $entry = $DB->get_record_sql(
                "SELECT qbe.id
                   FROM {question_bank_entries} qbe
                   JOIN {question_categories} qc ON qc.id = qbe.questioncategoryid
                  WHERE qc.contextid = :contextid AND qbe.idnumber = :idnumber",
                ['contextid' => $bankContext->id, 'idnumber' => $qCode]
            );

            if ($entry) {
                $versions = $DB->get_records(
                    'question_versions',
                    ['questionbankentryid' => $entry->id, 'status' => 'ready'],
                    'version DESC',
                    '*',
                    0,
                    1
                );
                if (!$versions) {
                    throw new RuntimeException('Chybi dostupna verze otazky ' . $qCode);
                }
                $qid = (int)reset($versions)->questionid;
                $entryId = (int)$entry->id;

                $existingQ = $DB->get_record('question', ['id' => $qid]);
                $existingAns = array_values($DB->get_records('question_answers', ['question' => $qid], 'id ASC'));
                $currentAnswersSig = [];
                foreach ($existingAns as $ea) {
                    $currentAnswersSig[] = [
                        'answer' => trim((string)$ea->answer),
                        'feedback' => trim((string)$ea->feedback),
                        'fraction' => round((float)$ea->fraction, 4),
                    ];
                }
                $needsUpdate = !$existingQ
                    || trim((string)$existingQ->name) !== trim($expectedName)
                    || trim((string)$existingQ->questiontext) !== trim($expectedQuestionHtml)
                    || $currentAnswersSig !== $expectedAnswersSig;

                if ($needsUpdate) {
                    $existingQuestionData = question_bank::load_question_data($qid);
                    $updateForm = clone $form;
                    $updateForm->id = $qid;
                    $updateForm->category = "{$qcat->id},{$bankContext->id}";
                    $saved = question_bank::get_qtype('multichoice')->save_question($existingQuestionData, $updateForm);
                    $qid = (int)$saved->id;
                    $entryId = (int)$DB->get_field(
                        'question_versions',
                        'questionbankentryid',
                        ['questionid' => $qid],
                        MUST_EXIST
                    );
                    $updated++;
                }
            } else {
                $saved = question_bank::get_qtype('multichoice')->save_question(
                    (object)['qtype' => 'multichoice'],
                    $form
                );
                $qid = (int)$saved->id;
                $entryId = (int)$DB->get_field(
                    'question_versions',
                    'questionbankentryid',
                    ['questionid' => $qid],
                    MUST_EXIST
                );
                $imported++;
            }

            $total++;
            $qVersionNum = (int)($DB->get_field('question_versions', 'version', ['questionid' => $qid]) ?: 1);
            $answerKeyHash = polarita_compute_question_answer_key_hash(
                $qCode,
                $expectedName,
                $expectedQuestionHtml,
                $expectedAnswersSig
            );
            $byCategory[$catCode][] = [
                'entryid' => $entryId,
                'questionbankentryid' => $entryId,
                'questionid' => $qid,
                'code' => $qCode,
                'version' => $qVersionNum,
                'moodle_version' => $qVersionNum,
                'weight' => 1.0,
                'verze' => (string)($q['verze'] ?? '2027-01-r2'),
                'ucinnost_od' => (string)($q['ucinnost_od'] ?? '2027-01-01'),
                'answer_key_hash' => $answerKeyHash,
            ];
        }
    }

    return [
        'imported' => $imported,
        'updated' => $updated,
        'total' => $total,
        'by_category' => $byCategory,
        'category_ids' => $categoryIds,
        'bank_context_id' => (int)$bankContext->id,
    ];
}

/**
 * Deterministicky vybere dve odlisne (disjunktni pri dostatecnem fondu) sady otazek pro arch A a arch B.
 *
 * @return array{variant_a: list<array<string, mixed>>, variant_b: list<array<string, mixed>>, overlap_count: int}
 */
function polarita_select_offline_variants(
    string $shortname,
    array $categoryCodes,
    array $byCategory,
    int $targetCount,
    string $catalogVersion = '2027-01-r2'
): array {
    $orderedQueues = [];
    foreach ($categoryCodes as $catCode) {
        $items = array_values($byCategory[$catCode] ?? []);
        usort($items, static function (array $a, array $b) use ($shortname, $catalogVersion, $catCode): int {
            $ha = hash('sha256', "{$shortname}|{$catalogVersion}|{$catCode}|{$a['code']}");
            $hb = hash('sha256', "{$shortname}|{$catalogVersion}|{$catCode}|{$b['code']}");
            return strcmp($ha, $hb);
        });
        $orderedQueues[$catCode] = $items;
    }

    $pickRoundRobin = static function (array &$queues, int $needed, array $excludeEntries = []): array {
        $picked = [];
        $seen = [];
        $cursors = [];
        foreach (array_keys($queues) as $code) {
            $cursors[$code] = 0;
        }
        while (count($picked) < $needed) {
            $added = false;
            foreach ($queues as $code => $list) {
                while ($cursors[$code] < count($list)) {
                    $candidate = $list[$cursors[$code]];
                    $cursors[$code]++;
                    $eid = (int)$candidate['entryid'];
                    if (isset($excludeEntries[$eid]) || isset($seen[$eid])) {
                        continue;
                    }
                    $picked[] = $candidate;
                    $seen[$eid] = true;
                    $added = true;
                    if (count($picked) >= $needed) {
                        break 2;
                    }
                    break;
                }
            }
            if (!$added) {
                break;
            }
        }
        return $picked;
    };

    $variantA = $pickRoundRobin($orderedQueues, $targetCount);
    if (count($variantA) < $targetCount) {
        throw new RuntimeException(
            'Nedostatek otazek pro variantu A v kategoriich (' . implode(',', $categoryCodes) . '): pozadovano ' . $targetCount . ', nalezeno ' . count($variantA)
        );
    }

    $usedByA = [];
    foreach ($variantA as $item) {
        $usedByA[(int)$item['entryid']] = true;
    }

    // Varianta B vybira primarne z dosud nepouzitych otazek (0 % prekryv kdyz je fond >= 2 * targetCount).
    $variantB = $pickRoundRobin($orderedQueues, $targetCount, $usedByA);
    if (count($variantB) < $targetCount) {
        $usedByB = [];
        foreach ($variantB as $item) {
            $usedByB[(int)$item['entryid']] = true;
        }
        $fallbackPool = array_reverse($variantA);
        foreach ($fallbackPool as $item) {
            if (count($variantB) >= $targetCount) {
                break;
            }
            if (!isset($usedByB[(int)$item['entryid']])) {
                $variantB[] = $item;
                $usedByB[(int)$item['entryid']] = true;
            }
        }
    }

    if (count($variantB) < $targetCount) {
        throw new RuntimeException(
            'Nedostatek otazek pro variantu B v kategoriich (' . implode(',', $categoryCodes) . '): pozadovano ' . $targetCount . ', nalezeno ' . count($variantB)
        );
    }

    $aIds = array_map(static fn(array $item): int => (int)$item['questionid'], $variantA);
    $bIds = array_map(static fn(array $item): int => (int)$item['questionid'], $variantB);
    $overlapCount = count(array_intersect($aIds, $bIds));
    if ($aIds === $bIds || $overlapCount >= $targetCount) {
        throw new RuntimeException("Prezenční varianty A a B pro {$shortname} nesmí obsahovat totožnou sadu otázek.");
    }

    return [
        'variant_a' => $variantA,
        'variant_b' => $variantB,
        'overlap_count' => $overlapCount,
    ];
}

/**
 * Vypocte kanonicky SHA-256 otisk konkretni verze otazky a jejich odpovedi z Moodle DB.
 */
function polarita_compute_question_answer_key_hash(string $qCode, string $name, string $questionText, array $answersSig): string {
    return hash(
        'sha256',
        json_encode(
            [
                'code' => $qCode,
                'name' => trim($name),
                'text' => trim($questionText),
                'answers' => $answersSig,
            ],
            JSON_UNESCAPED_UNICODE | JSON_THROW_ON_ERROR
        )
    );
}

/**
 * Sestavi mapu katalogovych metadat otazek (verze, ucinnost_od) podle kodu otazky.
 *
 * @return array<string, array{verze: string, ucinnost_od: string}>
 */
function polarita_index_catalog_question_meta(array $categoriesByCode, array $catalogGovernance = []): array {
    $defaultVerze = (string)($catalogGovernance['verze'] ?? '2027-01-r2');
    $defaultUcinnost = (string)($catalogGovernance['ucinnost_od'] ?? '2027-01-01');
    $metaByCode = [];
    foreach ($categoriesByCode as $cat) {
        foreach (($cat['questions'] ?? []) as $q) {
            $code = trim((string)($q['code'] ?? ''));
            if ($code === '') {
                continue;
            }
            $metaByCode[$code] = [
                'verze' => (string)($q['verze'] ?? $defaultVerze),
                'ucinnost_od' => (string)($q['ucinnost_od'] ?? $defaultUcinnost),
            ];
        }
    }
    return $metaByCode;
}

/**
 * Jednotny kanonicky vypocet polozky a SHA-256 otisku manifestu archu (sdileny pro import i cteni z DB).
 *
 * @return array{rows_a: list<array<string, mixed>>, rows_b: list<array<string, mixed>>, weights_a: list<float>, weights_b: list<float>, variant_a_hash: string, variant_b_hash: string, core: array<string, mixed>, manifest_sha256: string}
 */
function polarita_compute_offline_manifest_hashes(
    string $shortname,
    int $offlineQuizId,
    array $variantAItems,
    array $variantBItems,
    int $overlapCount,
    array $catalogGovernance,
    array $meta = [],
    array $catalogMetaByCode = []
): array {
    $defaultVerze = (string)($catalogGovernance['verze'] ?? '2027-01-r2');
    $defaultUcinnost = (string)($catalogGovernance['ucinnost_od'] ?? '2027-01-01');

    $mapItems = static function (array $items) use ($defaultVerze, $defaultUcinnost, $catalogMetaByCode): array {
        $rows = [];
        foreach (array_values($items) as $idx => $item) {
            $qCode = (string)$item['code'];
            $entryId = (int)($item['questionbankentryid'] ?? $item['entryid'] ?? 0);
            $version = (int)($item['version'] ?? $item['moodle_version'] ?? 1);
            $weight = round((float)($item['weight'] ?? 1.0), 4);
            if ($weight <= 0.0) {
                $weight = 1.0;
            }
            $catMeta = $catalogMetaByCode[$qCode] ?? null;
            $itemVerze = is_array($catMeta) && !empty($catMeta['verze'])
                ? (string)$catMeta['verze']
                : (string)($item['verze'] ?? $defaultVerze);
            $itemUcinnost = is_array($catMeta) && !empty($catMeta['ucinnost_od'])
                ? (string)$catMeta['ucinnost_od']
                : (string)($item['ucinnost_od'] ?? $defaultUcinnost);
            $rows[] = [
                'slot' => $idx + 1,
                'code' => $qCode,
                'questionid' => (int)$item['questionid'],
                'questionbankentryid' => $entryId,
                'entryid' => $entryId,
                'version' => $version,
                'moodle_version' => $version,
                'weight' => $weight,
                'verze' => $itemVerze,
                'ucinnost_od' => $itemUcinnost,
                'answer_key_hash' => (string)($item['answer_key_hash'] ?? ''),
            ];
        }
        return $rows;
    };

    $rowsA = $mapItems($variantAItems);
    $rowsB = $mapItems($variantBItems);
    $weightsA = array_map(static fn(array $r): float => (float)$r['weight'], $rowsA);
    $weightsB = array_map(static fn(array $r): float => (float)$r['weight'], $rowsB);
    $hashA = hash('sha256', json_encode($rowsA, JSON_UNESCAPED_UNICODE | JSON_THROW_ON_ERROR));
    $hashB = hash('sha256', json_encode($rowsB, JSON_UNESCAPED_UNICODE | JSON_THROW_ON_ERROR));

    $core = [
        'schema' => 'polarita.offlinequiz-manifest.v2',
        'immutable' => true,
        'course_code' => $shortname,
        'offlinequiz_id' => $offlineQuizId,
        'group_a_id' => (int)($meta['group_a_id'] ?? 0),
        'group_b_id' => (int)($meta['group_b_id'] ?? 0),
        'term_codes' => array_values($meta['term_codes'] ?? []),
        'catalog_version' => $defaultVerze,
        'ucinnost_od' => $defaultUcinnost,
        'schvalil_garant' => (string)($catalogGovernance['schvalil_garant'] ?? ''),
        'posledni_kontrola_ticr' => (string)($catalogGovernance['posledni_kontrola_ticr'] ?? ''),
        'overlap_count' => $overlapCount,
        'weights_a' => $weightsA,
        'weights_b' => $weightsB,
        'variant_a_hash' => $hashA,
        'variant_b_hash' => $hashB,
        'variant_a' => $rowsA,
        'variant_b' => $rowsB,
    ];
    $manifestSha = hash('sha256', json_encode($core, JSON_UNESCAPED_UNICODE | JSON_THROW_ON_ERROR));

    return [
        'rows_a' => $rowsA,
        'rows_b' => $rowsB,
        'weights_a' => $weightsA,
        'weights_b' => $weightsB,
        'variant_a_hash' => $hashA,
        'variant_b_hash' => $hashB,
        'core' => $core,
        'manifest_sha256' => $manifestSha,
    ];
}

/**
 * Nacte presne zafixovane polozky konkretni varianty offlinequiz primo z Moodle DB (bez prepsani novejsi verzi v bance).
 *
 * @return list<array<string, mixed>>
 */
function polarita_load_offline_group_items_from_db(
    stdClass $quiz,
    stdClass $group,
    array $catalogGovernance = [],
    array $catalogMetaByCode = []
): array {
    global $DB;

    $rows = $DB->get_records_sql(
        "SELECT ogq.id AS ogqid,
                ogq.slot,
                ogq.position,
                ogq.maxmark,
                ogq.questionid,
                q.name AS qname,
                q.questiontext,
                q.defaultmark,
                qv.questionbankentryid,
                qv.version AS qversion,
                qbe.idnumber AS qcode
           FROM {offlinequiz_group_questions} ogq
           JOIN {question} q ON q.id = ogq.questionid
           LEFT JOIN {question_versions} qv ON qv.questionid = ogq.questionid
           LEFT JOIN {question_bank_entries} qbe ON qbe.id = qv.questionbankentryid
          WHERE ogq.offlinequizid = :oqid
            AND ogq.offlinegroupid = :gid
          ORDER BY ogq.slot ASC, ogq.position ASC, ogq.id ASC",
        ['oqid' => (int)$quiz->id, 'gid' => (int)$group->id]
    );

    $items = [];
    $slotNum = 0;
    foreach ($rows as $row) {
        $slotNum++;
        $qid = (int)$row->questionid;
        $entryId = (int)($row->questionbankentryid ?? 0);
        $qVersion = (int)($row->qversion ?? 1);
        $qCode = trim((string)($row->qcode ?? ''));
        if ($qCode === '') {
            $qCode = 'Q-' . $qid;
        }
        $weight = (float)$row->maxmark;
        if ($weight <= 0.0) {
            $weight = (float)($row->defaultmark ?: 1.0);
        }
        $weight = round($weight, 4);

        $ansRows = array_values($DB->get_records('question_answers', ['question' => $qid], 'id ASC'));
        $ansSig = [];
        foreach ($ansRows as $ea) {
            $ansSig[] = [
                'answer' => trim((string)$ea->answer),
                'feedback' => trim((string)$ea->feedback),
                'fraction' => round((float)$ea->fraction, 4),
            ];
        }
        $answerKeyHash = polarita_compute_question_answer_key_hash(
            $qCode,
            (string)$row->qname,
            (string)$row->questiontext,
            $ansSig
        );
        $catMeta = $catalogMetaByCode[$qCode] ?? null;

        $items[] = [
            'slot' => $slotNum,
            'code' => $qCode,
            'questionid' => $qid,
            'questionbankentryid' => $entryId,
            'entryid' => $entryId,
            'version' => $qVersion,
            'moodle_version' => $qVersion,
            'weight' => $weight,
            'verze' => is_array($catMeta) && !empty($catMeta['verze'])
                ? (string)$catMeta['verze']
                : (string)($catalogGovernance['verze'] ?? '2027-01-r2'),
            'ucinnost_od' => is_array($catMeta) && !empty($catMeta['ucinnost_od'])
                ? (string)$catMeta['ucinnost_od']
                : (string)($catalogGovernance['ucinnost_od'] ?? '2027-01-01'),
            'answer_key_hash' => $answerKeyHash,
        ];
    }

    return $items;
}

/**
 * Sestavi nemenný (frozen) manifest obou prezencnich variant A/B pro kontrolu garanta ke zkouskovemu terminu.
 *
 * @return array<string, mixed>
 */
function polarita_build_offline_sheet_manifest(
    string $shortname,
    int $offlineQuizId,
    array $variantAItems,
    array $variantBItems,
    int $overlapCount,
    array $catalogGovernance,
    array $meta = [],
    array $catalogMetaByCode = []
): array {
    $computed = polarita_compute_offline_manifest_hashes(
        $shortname,
        $offlineQuizId,
        $variantAItems,
        $variantBItems,
        $overlapCount,
        $catalogGovernance,
        $meta,
        $catalogMetaByCode
    );
    $manifestSha = (string)$computed['manifest_sha256'];
    $manifest = $computed['core'];
    $manifest['manifest_sha256'] = $manifestSha;
    $manifest['manifest_id'] = "{$shortname}:oq{$offlineQuizId}:" . substr($manifestSha, 0, 12);
    $manifest['frozen'] = true;
    $manifest['frozen_at'] = (string)($meta['frozen_at'] ?? gmdate('Y-m-d\TH:i:s\Z'));
    $manifest['locked_by_results'] = (bool)($meta['locked_by_results'] ?? false);
    return $manifest;
}

/**
 * Overi, ze kazda pozice (slot, questionid, questionbankentryid, version, weight, answer_key_hash)
 * ulozeneho nemenneho manifestu presne souhlasi se skutecne pouzitym archem v Moodle DB.
 *
 * @return array{ok: bool, total: int, mismatches: list<string>}
 */
function polarita_verify_frozen_manifest_matches_db(array $manifest, array $pinnedA, array $pinnedB): array {
    $mismatches = [];
    $total = 0;
    foreach (['variant_a' => $pinnedA, 'variant_b' => $pinnedB] as $vKey => $expectedRows) {
        $manifestRows = is_array($manifest[$vKey] ?? null) ? array_values($manifest[$vKey]) : [];
        if (count($manifestRows) !== count($expectedRows)) {
            $mismatches[] = "{$vKey}: pocet polozek v manifestu (" . count($manifestRows) . ") != DB (" . count($expectedRows) . ")";
            continue;
        }
        foreach ($expectedRows as $idx => $dbRow) {
            $total++;
            $mRow = $manifestRows[$idx] ?? null;
            if (!is_array($mRow)) {
                $mismatches[] = "{$vKey}[{$idx}]: chybi polozka";
                continue;
            }
            $mEntryId = (int)($mRow['questionbankentryid'] ?? $mRow['entryid'] ?? 0);
            $mVersion = (int)($mRow['version'] ?? $mRow['moodle_version'] ?? 0);
            $mWeight = round((float)($mRow['weight'] ?? 1.0), 4);
            if ((int)($mRow['slot'] ?? 0) !== (int)$dbRow['slot']
                    || (int)($mRow['questionid'] ?? 0) !== (int)$dbRow['questionid']
                    || $mEntryId !== (int)$dbRow['questionbankentryid']
                    || $mVersion !== (int)$dbRow['version']
                    || abs($mWeight - (float)$dbRow['weight']) > 1e-6
                    || (string)($mRow['answer_key_hash'] ?? '') !== (string)$dbRow['answer_key_hash']) {
                $mismatches[] = sprintf(
                    '%s slot %d: manifest(qid=%d,entry=%d,v=%d) != db(qid=%d,entry=%d,v=%d)',
                    $vKey,
                    (int)$dbRow['slot'],
                    (int)($mRow['questionid'] ?? 0),
                    $mEntryId,
                    $mVersion,
                    (int)$dbRow['questionid'],
                    (int)$dbRow['questionbankentryid'],
                    (int)$dbRow['version']
                );
            }
        }
    }
    return [
        'ok' => empty($mismatches),
        'total' => $total,
        'mismatches' => $mismatches,
    ];
}

/**
 * Ulozi nemenný manifest ke konkretnimu archu a terminu (write-once pro historicke verze; pri vysledcich nikdy neprepise zmrazeny manifest).
 */
function polarita_persist_frozen_manifest(
    string $shortname,
    int $offlineQuizId,
    array $manifest,
    bool $preserveExistingActive = false,
    array $termCodes = []
): void {
    $manifestHash = (string)$manifest['manifest_sha256'];
    $hashPrefix = substr($manifestHash, 0, 12);
    $manifestJson = json_encode($manifest, JSON_UNESCAPED_UNICODE | JSON_PRETTY_PRINT | JSON_THROW_ON_ERROR);

    $isLocked = $preserveExistingActive || !empty($manifest['locked_by_results']);

    // 1. Nemenný (write-once) archiv podle konkretniho archu a otisku (nikdy se neprepise).
    $frozenKey = "offline_manifest_frozen_{$shortname}_{$hashPrefix}";
    if (!get_config('polarita_akademie', $frozenKey)) {
        set_config($frozenKey, $manifestJson, 'polarita_akademie');
    }
    $frozenOqKey = "offline_manifest_frozen_oq_{$offlineQuizId}_{$hashPrefix}";
    if (!get_config('polarita_akademie', $frozenOqKey)) {
        set_config($frozenOqKey, $manifestJson, 'polarita_akademie');
    }
    // 2. Vazba ke konkretnim terminum:
    //    - Dokud zkouska nezacala (0 vysledku, !$isLocked), udrzuj nevyuzite terminy v 100% souladu s aktualnimi archy A/B.
    //    - Jakmile existuje vysledek ($isLocked), zmrazeny manifest terminu se NIKDY neprepise!
    foreach ($termCodes as $termCode) {
        $cleanTerm = preg_replace('/[^A-Za-z0-9._-]+/', '_', (string)$termCode);
        if ($cleanTerm !== '') {
            $termKey = "offline_manifest_term_{$cleanTerm}";
            $existingTerm = (string)(get_config('polarita_akademie', $termKey) ?: '');
            if ($isLocked) {
                if ($existingTerm === '') {
                    set_config($termKey, $manifestJson, 'polarita_akademie');
                }
            } else {
                $existingTermDec = $existingTerm !== '' ? json_decode($existingTerm, true) : null;
                $existingTermSha = is_array($existingTermDec) ? (string)($existingTermDec['manifest_sha256'] ?? '') : '';
                if ($existingTermSha !== $manifestHash) {
                    set_config($termKey, $manifestJson, 'polarita_akademie');
                }
            }
        }
    }

    // 3. Aktivni odkaz pro offlinequiz a kurz — pri uzamceni vysledky NIKDY neprepise platny zmrazeny manifest.
    $byOqKey = "offline_manifest_by_oq_{$offlineQuizId}";
    $existingByOq = (string)(get_config('polarita_akademie', $byOqKey) ?: '');
    $existingByOqDec = $existingByOq !== '' ? json_decode($existingByOq, true) : null;
    $existingByOqSha = is_array($existingByOqDec) ? (string)($existingByOqDec['manifest_sha256'] ?? '') : '';
    if (!$isLocked || $existingByOq === '') {
        if ($existingByOqSha !== $manifestHash) {
            set_config($byOqKey, $manifestJson, 'polarita_akademie');
        }
        $existingCourseSha = (string)(get_config('polarita_akademie', "offline_manifest_sha256_{$shortname}") ?: '');
        if ($existingCourseSha !== $manifestHash) {
            set_config("offline_manifest_json_{$shortname}", $manifestJson, 'polarita_akademie');
            set_config("offline_manifest_sha256_{$shortname}", $manifestHash, 'polarita_akademie');
        }
    }

    if (is_dir('/var/lib/polarita-vzory') && is_writable('/var/lib/polarita-vzory')) {
        $immutableFile = "/var/lib/polarita-vzory/offlinequiz-manifest-{$shortname}-oq{$offlineQuizId}-{$hashPrefix}.json";
        if (!file_exists($immutableFile)) {
            @file_put_contents($immutableFile, $manifestJson . "\n");
        }
        $activeFile = "/var/lib/polarita-vzory/offlinequiz-manifest-{$shortname}.json";
        if (!$isLocked || !file_exists($activeFile)) {
            $desiredContent = $manifestJson . "\n";
            if (!file_exists($activeFile) || @file_get_contents($activeFile) !== $desiredContent) {
                @file_put_contents($activeFile, $desiredContent);
            }
        }
    }
}

/**
 * Rovnomerne (round-robin) vybere zadany pocet otazek napric kategoriemi.
 *
 * @return list<array{entryid: int, questionid: int, code: string}>
 */
function polarita_select_questions_balanced(array $categoryCodes, array $byCategory, int $targetCount): array {
    $selected = [];
    $seenEntries = [];
    $queues = [];
    foreach ($categoryCodes as $catCode) {
        $queues[] = array_values($byCategory[$catCode] ?? []);
    }

    $round = 0;
    while (count($selected) < $targetCount) {
        $addedInRound = false;
        foreach ($queues as $list) {
            if (isset($list[$round])) {
                $item = $list[$round];
                if (!isset($seenEntries[$item['entryid']])) {
                    $selected[] = $item;
                    $seenEntries[$item['entryid']] = true;
                    $addedInRound = true;
                    if (count($selected) >= $targetCount) {
                        break 2;
                    }
                }
            }
        }
        if (!$addedInRound) {
            break;
        }
        $round++;
    }

    if (count($selected) < $targetCount) {
        throw new RuntimeException(
            'Nedostatek otazek v kategoriich (' . implode(',', $categoryCodes) . '): pozadovano ' . $targetCount . ', nalezeno ' . count($selected)
        );
    }

    return $selected;
}

/**
 * Idempotentne vytvori nebo aktualizuje mod_page lekce a vrati jejich course_modules.
 *
 * @return list<stdClass>
 */
function polarita_ensure_lessons(stdClass $course, string $shortname, array $modules): array {
    $lessonCms = [];
    foreach (array_values($modules) as $index => $mod) {
        $idx = $index + 1;
        $cmIdnumber = "{$shortname}-MOD-{$idx}";
        $html = (string)$mod['content_html'];
        $lessonCms[] = polarita_upsert_module($course, 'page', $cmIdnumber, (string)$mod['name'], [
            'section' => 1,
            'visible' => 1,
            'display' => RESOURCELIB_DISPLAY_AUTO,
            'printintro' => 0,
            'printlastmodified' => 0,
            'contentformat' => FORMAT_HTML,
            'content' => $html,
            'page' => ['text' => $html, 'format' => FORMAT_HTML, 'itemid' => 0],
            'completion' => 2,
            'completionview' => 1,
        ]);
    }
    return $lessonCms;
}

/**
 * Sestavi uvodni pruvodce kurzem (nazev, osnova, tlacitka "Zacit prvni lekci" a "Pokracovat").
 */
function polarita_build_course_intro_html(stdClass $course, array $courseData, array $lessonCms): string {
    $esc = static fn(string $text): string => htmlspecialchars($text, ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8');
    $courseName = $esc((string)$courseData['name']);
    $courseSummary = $esc((string)($courseData['summary'] ?? ''));
    $requiresInPerson = !empty($courseData['requires_in_person_exam']) || !empty($courseData['offline_quiz']);
    $quizData = $courseData['quiz'] ?? [];
    $qCount = (int)($quizData['question_count'] ?? 0);
    $timeLimit = (int)($quizData['time_limit_minutes'] ?? 0);
    $passingPct = (int)round((float)($quizData['passing_grade_pct'] ?? 80));
    $attempts = (int)($quizData['attempts_allowed'] ?? 0);
    $attemptsText = $attempts > 0 ? "maximálně {$attempts} pokusy" : 'neomezený počet pokusů';

    $firstLessonUrl = '#section-1';
    if (!empty($lessonCms)) {
        $firstLessonUrl = '/mod/page/view.php?id=' . (int)$lessonCms[0]->id;
    }

    $syllabusItems = '';
    foreach (array_values($courseData['modules'] ?? []) as $idx => $mod) {
        $num = $idx + 1;
        $modName = $esc((string)($mod['name'] ?? "Lekce {$num}"));
        $syllabusItems .= "<li><strong>Lekce {$num}:</strong> {$modName}</li>\n";
    }
    $syllabusItems .= "<li><strong>Online test:</strong> {$qCount} otázek, časový limit {$timeLimit} minut, hranice úspěchu {$passingPct} %, {$attemptsText}.</li>\n";
    if ($requiresInPerson) {
        $syllabusItems .= "<li><strong>Potvrzení online přípravy a výběr termínu:</strong> po úspěšném online testu (&ge; {$passingPct} %) se odemkne potvrzení o online přípravě a pokyn k výběru termínu prezenční zkoušky.</li>\n";
        $syllabusItems .= "<li><strong>Prezenční komisionální zkouška a konečný doklad:</strong> písemný test (arch A/B) a ústní přezkoušení před 3člennou komisí; konečný doklad o složení zkoušky se zpřístupní výhradně až po vyhovující prezenční zkoušce.</li>\n";
    } else {
        $certTitle = $esc((string)($courseData['certificate_title'] ?? 'Osvědčení'));
        $syllabusItems .= "<li><strong>Výstup kurzu:</strong> {$certTitle} (zpřístupní se po splnění online testu na alespoň {$passingPct} %).</li>\n";
    }

    return <<<HTML
<div class="polarita-kurz-uvod">
  <h3>{$courseName}</h3>
  <p>{$courseSummary}</p>
  <p class="polarita-kurz-akce">
    <a class="btn btn-primary" href="{$firstLessonUrl}">Začít první lekci</a>
    <a class="btn btn-secondary" href="#section-1">Pokračovat</a>
  </p>
  <p><small>Při prvním vstupu zvolte <strong>Začít první lekci</strong>. Při návratu ke studiu zvolte <strong>Pokračovat</strong> — splněné lekce jsou označeny jako dokončené a navážete přímo na zbývající části.</small></p>
  <h4>Osnova kurzu</h4>
  <ol>
{$syllabusItems}  </ol>
  <p><small>Potřebujete poradit s postupem nebo termínem zkoušky? Kontaktujte podporu Akademie Polarita: <a href="tel:+420217217314">+420 217 217 314</a> · <a href="mailto:info@polarita.cz">info@polarita.cz</a>.</small></p>
</div>
HTML;
}

/**
 * Nastavi pruvodni texty sekci kurzu (sekce 0: nazev, osnova, "Zacit prvni lekci" / "Pokracovat").
 */
function polarita_ensure_course_guidance(stdClass $course, array $courseData, array $lessonCms): void {
    global $DB;

    $introHtml = polarita_build_course_intro_html($course, $courseData, $lessonCms);
    $requiresInPerson = !empty($courseData['requires_in_person_exam']) || !empty($courseData['offline_quiz']);

    $sectionMeta = [
        0 => [
            'name' => 'Přehled a osnova kurzu',
            'summary' => $introHtml,
        ],
        1 => [
            'name' => 'Studijní materiály',
            'summary' => '<p>Projděte postupně všechny studijní lekce níže. Každá lekce se po zobrazení označí jako splněná a odemkne závěrečný online test.</p>',
        ],
        2 => [
            'name' => 'Ověření znalostí',
            'summary' => $requiresInPerson
                ? '<p>Nejprve dokončete všechny studijní lekce a složte online test (min. 80 %). Následuje prezenční komisionální zkouška před 3člennou komisí.</p>'
                : '<p>Po projití studijních lekcí spusťte online test. Podmínkou úspěšného splnění je dosažení alespoň 80 %.</p>',
        ],
        3 => [
            'name' => 'Osvědčení',
            'summary' => $requiresInPerson
                ? '<p>Po úspěšném online testu (&ge; 80 %) se odemkne <strong>Potvrzení o absolvování online přípravy a výběr termínu prezenční zkoušky</strong>. Po zaznamenání vyhovující prezenční komisionální zkoušky (&ge; 80 %) se zde zpřístupní <strong>informativní PDF potvrzení</strong> (informativní náhled, nenahrazuje podepsaný originál od zkušební komise). Podepsaný originál osvědčení se všemi náležitostmi a přesným datem konce 3leté platnosti od <strong>data zkoušky</strong> vystavuje a předává zkušební komise / studijní oddělení Polarita s.r.o.</p>'
                : '<p>Po úspěšném splnění online testu (&ge; 80 %) je zde připraveno potvrzení / osvědčení o absolvování programu.</p>',
        ],
    ];

    foreach ($sectionMeta as $secNum => $meta) {
        $sec = $DB->get_record('course_sections', ['course' => $course->id, 'section' => $secNum]);
        if ($sec) {
            course_update_section($course, $sec, [
                'name' => $meta['name'],
                'summary' => $meta['summary'],
                'summaryformat' => FORMAT_HTML,
            ]);
        }
    }
}

/**
 * Sestavi srozumitelne zadani pred spustenim online testu (pocet otazek, cas, hranice, pokusy, oprava, podpora).
 */
function polarita_build_quiz_intro_html(array $courseData): string {
    $quizData = $courseData['quiz'];
    $qCount = (int)$quizData['question_count'];
    $timeLimit = (int)$quizData['time_limit_minutes'];
    $passingPct = (int)round((float)$quizData['passing_grade_pct']);
    $attempts = (int)$quizData['attempts_allowed'];
    $isTrenazer = (($courseData['qualification_type'] ?? '') === 'trenazer');
    $requiresInPerson = !empty($courseData['requires_in_person_exam']) || !empty($courseData['offline_quiz']);

    $attemptsLabel = $attempts > 0 ? "maximálně {$attempts} pokusy" : 'neomezený počet pokusů';
    $prereqLine = $isTrenazer
        ? '<li><strong>Zpětná vazba:</strong> Cvičný režim s okamžitým vyhodnocením odpovědí pro přípravu na zkoušku u TIČR.</li>'
        : '<li><strong>Podmínka spuštění:</strong> Nejprve zobrazte a projděte všechny studijní lekce v sekci <em>Studijní materiály</em>.</li>';

    if ($attempts === 2) {
        $retryBlock = <<<HTML
  <p><strong>Postup při neúspěchu:</strong></p>
  <ul>
    <li><strong>Po neúspěšném 1. pokusu:</strong> Využijte <strong>opravný 2. pokus</strong> — doporučujeme si nejprve zopakovat příslušné lekce ve studijních materiálech. Počet zbývajících pokusů vidíte přímo pod tímto zadáním.</li>
    <li><strong>Po vyčerpání obou pokusů:</strong> Kontaktujte podporu Akademie Polarita pro domluvení nového termínu na telefonu <a href="tel:+420217217314">+420 217 217 314</a> nebo e-mailu <a href="mailto:info@polarita.cz">info@polarita.cz</a> (uveďte číslo objednávky a e-mail účastníka).</li>
  </ul>
HTML;
    } elseif ($attempts > 2) {
        $retryBlock = <<<HTML
  <p><strong>Postup při neúspěchu:</strong></p>
  <ul>
    <li><strong>Po neúspěšném pokusu:</strong> Využijte další opravný pokus (celkem máte {$attempts} pokusy; zbývající pokusy jsou zobrazeny níže).</li>
    <li><strong>Po vyčerpání všech pokusů:</strong> Kontaktujte podporu Akademie Polarita pro nový termín na telefonu <a href="tel:+420217217314">+420 217 217 314</a> nebo e-mailu <a href="mailto:info@polarita.cz">info@polarita.cz</a>.</li>
  </ul>
HTML;
    } else {
        $retryBlock = '<p><strong>Opakování:</strong> Trenažér nabízí neomezený počet pokusů. V případě technických dotazů kontaktujte podporu na <a href="tel:+420217217314">+420 217 217 314</a> nebo <a href="mailto:info@polarita.cz">info@polarita.cz</a>.</p>';
    }

    $outcomeNote = $requiresInPerson
        ? '<p><strong>Co odemkne úspěšný online test (&ge; ' . $passingPct . ' %):</strong> Úspěšný online test odemkne <strong>Potvrzení o absolvování online přípravy a výběr termínu prezenční zkoušky</strong>. Samotný online test neodemkne konečný doklad o složení zkoušky — ten se zpřístupní výhradně až po vyhovující prezenční komisionální zkoušce.</p>'
        : '<p><strong>Výsledek:</strong> Po dosažení alespoň ' . $passingPct . ' % se zpřístupní výstupní potvrzení v sekci <em>Osvědčení</em>.</p>';

    return <<<HTML
<div class="polarita-test-pokyny">
  <p><strong>Parametry online testu:</strong></p>
  <ul>
    <li><strong>Rozsah a čas:</strong> {$qCount} náhodně losovaných otázek bez duplicit z tematické banky kurzu, časový limit {$timeLimit} minut.</li>
    <li><strong>Hranice úspěchu a pokusy:</strong> hranice úspěchu {$passingPct} %, {$attemptsLabel} (zbývající pokusy jsou uvedeny přímo níže).</li>
    {$prereqLine}
  </ul>
{$retryBlock}
{$outcomeNote}
</div>
HTML;
}

/**
 * Rovnomerne (round-robin) rozdeli pozadovany pocet nahodne losovanych otazek mezi kategorie testu.
 *
 * @return array<string, int>
 */
function polarita_plan_random_counts_by_category(array $categoryCodes, array $byCategory, int $targetCount): array {
    $counts = [];
    $available = [];
    foreach ($categoryCodes as $catCode) {
        $counts[$catCode] = 0;
        $available[$catCode] = count($byCategory[$catCode] ?? []);
    }

    $assigned = 0;
    while ($assigned < $targetCount) {
        $addedInRound = false;
        foreach ($categoryCodes as $catCode) {
            if ($counts[$catCode] < $available[$catCode]) {
                $counts[$catCode]++;
                $assigned++;
                $addedInRound = true;
                if ($assigned >= $targetCount) {
                    break 2;
                }
            }
        }
        if (!$addedInRound) {
            break;
        }
    }

    if ($assigned < $targetCount) {
        throw new RuntimeException(
            'Nedostatek otazek pro nahodne losovani v kategoriich (' . implode(',', $categoryCodes) . '): pozadovano ' . $targetCount . ', dostupnych ' . $assigned
        );
    }

    return $counts;
}

/**
 * Prida nahodne losovane sloty z dane kategorie banky otazek pres Moodle 5.x question_set_references API.
 */
function polarita_add_random_slots_for_category(
    \mod_quiz\quiz_settings $quizObj,
    stdClass $quiz,
    int $categoryId,
    int $bankContextId,
    int $count
): void {
    global $DB;

    if ($count <= 0) {
        return;
    }

    $jointype = class_exists('\core\output\datafilter')
        ? \core\output\datafilter::JOINTYPE_ANY
        : 1;
    $catJointype = class_exists('\core_question\local\bank\condition')
        ? \core_question\local\bank\condition::JOINTYPE_DEFAULT
        : 1;
    $filtercondition = [
        'cat' => "{$categoryId},{$bankContextId}",
        'jointype' => $jointype,
        'filter' => [
            'category' => [
                'jointype' => $catJointype,
                'values' => [$categoryId],
                'filteroptions' => [
                    'includesubcategories' => false,
                ],
            ],
        ],
        'qpage' => 0,
        'qperpage' => 100,
        'tabname' => 'questions',
    ];

    $structure = $quizObj->get_structure();
    if (method_exists($structure, 'add_random_questions')) {
        $structure->add_random_questions(0, $count, $filtercondition);
        return;
    }

    if (function_exists('quiz_add_random_questions')) {
        quiz_add_random_questions($quiz, 0, $categoryId, $count);
        return;
    }

    // Bezpecny zalozni zapis primo do quiz_slots + question_set_references (Moodle 4.3+ / 5.x schema).
    $quizContext = context_module::instance((int)$quiz->cmid);
    $maxSlot = (int)$DB->get_field_sql(
        'SELECT COALESCE(MAX(slot), 0) FROM {quiz_slots} WHERE quizid = :quizid',
        ['quizid' => $quiz->id]
    );
    $filterJson = json_encode($filtercondition, JSON_THROW_ON_ERROR);
    for ($i = 0; $i < $count; $i++) {
        $nextSlot = $maxSlot + $i + 1;
        $slotId = (int)$DB->insert_record('quiz_slots', (object)[
            'slot' => $nextSlot,
            'quizid' => (int)$quiz->id,
            'page' => $nextSlot,
            'requireprevious' => 0,
            'maxmark' => 1.0,
        ]);
        $DB->insert_record('question_set_references', (object)[
            'usingcontextid' => (int)$quizContext->id,
            'component' => 'mod_quiz',
            'questionarea' => 'slot',
            'itemid' => $slotId,
            'questionscontextid' => $bankContextId,
            'filtercondition' => $filterJson,
        ]);
    }
}

/**
 * Idempotentne vytvori nebo aktualizuje online test (mod_quiz), nastavi nahodny vyber bez duplicit (question_set_references), gradepass i dostupnost po lekcich.
 */
function polarita_ensure_quiz(stdClass $course, array $courseData, array $byCategory, array $lessonCms = []): stdClass {
    global $DB;

    $shortname = (string)$courseData['code'];
    $quizData = $courseData['quiz'];
    $isTrenazer = (($courseData['qualification_type'] ?? '') === 'trenazer');
    $behaviour = $isTrenazer ? 'immediatefeedback' : 'deferredfeedback';
    $passingPct = (float)$quizData['passing_grade_pct'];
    $quizIntroHtml = polarita_build_quiz_intro_html($courseData);

    $quizAvailability = null;
    if (!$isTrenazer && !empty($lessonCms)) {
        $lessonConditions = [];
        $lessonShowc = [];
        foreach ($lessonCms as $lessonCm) {
            $lessonConditions[] = [
                'type' => 'completion',
                'cm' => (int)$lessonCm->id,
                'e' => 1,
            ];
            $lessonShowc[] = true;
        }
        $quizAvailability = [
            'op' => '&',
            'c' => $lessonConditions,
            'showc' => $lessonShowc,
        ];
    }

    $quizOptions = [
        'section' => 2,
        'visible' => 1,
        'introeditor' => ['text' => $quizIntroHtml, 'format' => FORMAT_HTML, 'itemid' => 0],
        'showdescription' => 1,
        'timeopen' => 0,
        'timeclose' => 0,
        'timelimit' => (int)$quizData['time_limit_minutes'] * 60,
        'overduehandling' => 'autosubmit',
        'graceperiod' => 0,
        'attempts' => (int)$quizData['attempts_allowed'],
        'grademethod' => QUIZ_GRADEHIGHEST,
        'decimalpoints' => 2,
        'questiondecimalpoints' => -1,
        'questionsperpage' => 1,
        'navmethod' => 'free',
        'shuffleanswers' => 1,
        'preferredbehaviour' => $behaviour,
        'grade' => 100.0,
        'gradepass' => $passingPct,
        'quizpassword' => '',
        'subnet' => '',
        'browsersecurity' => '-',
        'completion' => 2,
        'completionusegrade' => 1,
        'completionpassgrade' => 1,
        // Review options pro quiz_process_options() (Moodle 4.3+/5.x vyzaduje reviewmaxmarks i reviewmarks pro zobrazeni % v prehledu).
        'attemptduring' => $isTrenazer ? 1 : 0,
        'correctnessduring' => $isTrenazer ? 1 : 0,
        'maxmarksduring' => 1,
        'marksduring' => $isTrenazer ? 1 : 0,
        'specificfeedbackduring' => $isTrenazer ? 1 : 0,
        'generalfeedbackduring' => $isTrenazer ? 1 : 0,
        'rightanswerduring' => $isTrenazer ? 1 : 0,
        'overallfeedbackduring' => 0,
        'attemptimmediately' => 1,
        'correctnessimmediately' => 1,
        'maxmarksimmediately' => 1,
        'marksimmediately' => 1,
        'specificfeedbackimmediately' => 1,
        'generalfeedbackimmediately' => 1,
        'rightanswerimmediately' => $isTrenazer ? 1 : 0,
        'overallfeedbackimmediately' => 1,
        'attemptopen' => 1,
        'correctnessopen' => 1,
        'maxmarksopen' => 1,
        'marksopen' => 1,
        'specificfeedbackopen' => 1,
        'generalfeedbackopen' => 1,
        'rightansweropen' => $isTrenazer ? 1 : 0,
        'overallfeedbackopen' => 1,
        'attemptclosed' => 1,
        'correctnessclosed' => 1,
        'maxmarksclosed' => 1,
        'marksclosed' => 1,
        'specificfeedbackclosed' => 1,
        'generalfeedbackclosed' => 1,
        'rightanswerclosed' => $isTrenazer ? 1 : 0,
        'overallfeedbackclosed' => 1,
    ];
    if ($quizAvailability !== null) {
        $quizOptions['availabilityconditionsjson'] = json_encode($quizAvailability, JSON_THROW_ON_ERROR);
    }

    $cm = polarita_upsert_module($course, 'quiz', "{$shortname}-QUIZ", (string)$quizData['name'], $quizOptions);
    if ($quizAvailability !== null && json_decode($cm->availability ?? 'null', true) != $quizAvailability) {
        throw new RuntimeException("Online test {$shortname}-QUIZ nema nastavenou podminku predchoziho splneni vsech lekci.");
    }
    $quiz = $DB->get_record('quiz', ['id' => $cm->instance], '*', MUST_EXIST);
    $quiz->cmid = $cm->id;

    // Tvrdá pojistka Moodle 5.x review bitmasky, aby student v prehledu pokusu vzdy videl sve body i procenta.
    $minMarksMask = 0x1110; // IMMEDIATELY_AFTER | LATER_WHILE_OPEN | AFTER_CLOSE
    if ((((int)$quiz->reviewmaxmarks) & $minMarksMask) !== $minMarksMask
            || (((int)$quiz->reviewmarks) & $minMarksMask) !== $minMarksMask
            || (((int)$quiz->reviewoverallfeedback) & $minMarksMask) !== $minMarksMask) {
        $DB->set_field('quiz', 'reviewmaxmarks', ((int)$quiz->reviewmaxmarks) | 0x11110, ['id' => $quiz->id]);
        $DB->set_field('quiz', 'reviewmarks', ((int)$quiz->reviewmarks) | $minMarksMask, ['id' => $quiz->id]);
        $DB->set_field('quiz', 'reviewoverallfeedback', ((int)$quiz->reviewoverallfeedback) | $minMarksMask, ['id' => $quiz->id]);
        $quiz = $DB->get_record('quiz', ['id' => $quiz->id], '*', MUST_EXIST);
        $quiz->cmid = $cm->id;
    }

    // Zkontroluj existujici sloty: rozlis pevne (question_references) vs nahodne losovane (question_set_references).
    $existingSlots = $DB->get_records_sql(
        "SELECT qs.id, qs.slot, qr.id AS fixedrefid, qsr.id AS randomrefid
           FROM {quiz_slots} qs
           LEFT JOIN {question_references} qr
             ON qr.itemid = qs.id AND qr.component = 'mod_quiz' AND qr.questionarea = 'slot'
           LEFT JOIN {question_set_references} qsr
             ON qsr.itemid = qs.id AND qsr.component = 'mod_quiz' AND qsr.questionarea = 'slot'
          WHERE qs.quizid = :quizid
          ORDER BY qs.slot ASC",
        ['quizid' => $quiz->id]
    );

    $fixedSlotCount = 0;
    $randomSlotCount = 0;
    foreach ($existingSlots as $slotRow) {
        if (!empty($slotRow->fixedrefid)) {
            $fixedSlotCount++;
        }
        if (!empty($slotRow->randomrefid)) {
            $randomSlotCount++;
        }
    }

    $targetCount = (int)$quizData['question_count'];
    $hasRealAttempts = $DB->record_exists('quiz_attempts', ['quiz' => $quiz->id, 'preview' => 0]);
    $needsRandomRebuild = ($fixedSlotCount > 0 || $randomSlotCount !== $targetCount || count($existingSlots) !== $targetCount);
    $rebuiltSlots = false;

    if ($needsRandomRebuild && !$hasRealAttempts) {
        $quizObjForEdit = \mod_quiz\quiz_settings::create((int)$quiz->id);
        $structure = $quizObjForEdit->get_structure();
        if (!empty($existingSlots)) {
            $slotsDesc = array_reverse(array_values($existingSlots));
            foreach ($slotsDesc as $slotRow) {
                $structure->remove_slot((int)$slotRow->slot);
            }
        }

        $planByCategory = polarita_plan_random_counts_by_category($quizData['categories'], $byCategory, $targetCount);
        foreach ($planByCategory as $catCode => $drawCount) {
            if ($drawCount <= 0) {
                continue;
            }
            $firstItem = $byCategory[$catCode][0] ?? null;
            if (!$firstItem || empty($firstItem['entryid'])) {
                throw new RuntimeException("Chybi otazky v kategorii {$catCode} pro nahodny vyber testu {$shortname}-QUIZ.");
            }
            $catRow = $DB->get_record_sql(
                "SELECT qc.id, qc.contextid
                   FROM {question_categories} qc
                   JOIN {question_bank_entries} qbe ON qbe.questioncategoryid = qc.id
                  WHERE qbe.id = :entryid",
                ['entryid' => (int)$firstItem['entryid']],
                MUST_EXIST
            );
            $quizObjStep = \mod_quiz\quiz_settings::create((int)$quiz->id);
            polarita_add_random_slots_for_category(
                $quizObjStep,
                $quiz,
                (int)$catRow->id,
                (int)$catRow->contextid,
                $drawCount
            );
        }

        if (function_exists('quiz_repaginate_questions')) {
            quiz_repaginate_questions((int)$quiz->id, 1);
        }
        $rebuiltSlots = true;

        // Post-condition overeni: zadne pevne sloty, presne targetCount nahodnych slotu v question_set_references.
        $verifiedTotal = (int)$DB->count_records('quiz_slots', ['quizid' => $quiz->id]);
        $verifiedRandom = (int)$DB->count_records_sql(
            "SELECT COUNT(qsr.id)
               FROM {quiz_slots} qs
               JOIN {question_set_references} qsr
                 ON qsr.itemid = qs.id AND qsr.component = 'mod_quiz' AND qsr.questionarea = 'slot'
              WHERE qs.quizid = :quizid",
            ['quizid' => $quiz->id]
        );
        $verifiedFixed = (int)$DB->count_records_sql(
            "SELECT COUNT(qr.id)
               FROM {quiz_slots} qs
               JOIN {question_references} qr
                 ON qr.itemid = qs.id AND qr.component = 'mod_quiz' AND qr.questionarea = 'slot'
              WHERE qs.quizid = :quizid",
            ['quizid' => $quiz->id]
        );
        if ($verifiedTotal !== $targetCount || $verifiedRandom !== $targetCount || $verifiedFixed !== 0) {
            throw new RuntimeException(
                "Online test {$shortname}-QUIZ nema korektni nahodny vyber: total={$verifiedTotal}, random={$verifiedRandom}, fixed={$verifiedFixed}, cil={$targetCount}."
            );
        }
    }

    // Zapni promichani poradi otazek v sekcich testu pro kazdy novy pokus.
    $sections = $DB->get_records('quiz_sections', ['quizid' => $quiz->id]);
    foreach ($sections as $sectionRow) {
        if ((int)$sectionRow->shufflequestions !== 1) {
            $DB->set_field('quiz_sections', 'shufflequestions', 1, ['id' => $sectionRow->id]);
        }
    }

    if ($rebuiltSlots) {
        quiz_delete_previews($quiz);
    }

    $quizObj = \mod_quiz\quiz_settings::create((int)$quiz->id);
    $calculator = $quizObj->get_grade_calculator();
    $calculator->recompute_quiz_sumgrades();
    $calculator->update_quiz_maximum_grade(100.0);

    $gradeItem = grade_item::fetch([
        'courseid' => $course->id,
        'itemtype' => 'mod',
        'itemmodule' => 'quiz',
        'iteminstance' => $quiz->id,
        'itemnumber' => 0,
    ]);
    if ($gradeItem) {
        $changed = false;
        if ((float)$gradeItem->grademax !== 100.0) {
            $gradeItem->grademax = 100.0;
            $changed = true;
        }
        if ((float)$gradeItem->gradepass !== $passingPct) {
            $gradeItem->gradepass = $passingPct;
            $changed = true;
        }
        if ($changed) {
            $gradeItem->update();
        }
    }

    return $DB->get_record('quiz', ['id' => $quiz->id], '*', MUST_EXIST);
}

/**
 * Idempotentne vytvori oddeleny nehodnoceny cvicny test (neomezene procvicovani s okamzitym vysvetlenim)
 * pro kurzy s omezenym poctem pokusu, aniž by narusil hodnoceni ci podminky odemceni dokladu.
 */
function polarita_ensure_practice_quiz(stdClass $course, array $courseData, array $byCategory): ?stdClass {
    global $DB;

    $isTrenazer = (($courseData['qualification_type'] ?? '') === 'trenazer');
    if ($isTrenazer) {
        return null;
    }

    $shortname = (string)$courseData['code'];
    $quizData = $courseData['quiz'];
    $practiceCount = min(12, max(8, (int)$quizData['question_count']));
    $practiceIntro = <<<HTML
<div class="polarita-cvicny-test-pokyny">
  <p><strong>Neomezené procvičování s okamžitým vysvětlením (nehodnocené):</strong> Tento cvičný test slouží výhradně k přípravě na hodnocený online test. Po každé otázce ihned uvidíte správnost odpovědi, bodové hodnocení v procentech a odborné vysvětlení.</p>
  <p><small>Výsledek cvičného procvičování se nezapočítává do hodnocení kurzu a neovlivňuje zbývající pokusy v hodnoceném testu ani podmínky zpřístupnění dokladů.</small></p>
</div>
HTML;

    $practiceOptions = [
        'section' => 2,
        'visible' => 1,
        'introeditor' => ['text' => $practiceIntro, 'format' => FORMAT_HTML, 'itemid' => 0],
        'showdescription' => 1,
        'timeopen' => 0,
        'timeclose' => 0,
        'timelimit' => 0,
        'overduehandling' => 'autosubmit',
        'graceperiod' => 0,
        'attempts' => 0,
        'grademethod' => QUIZ_GRADEHIGHEST,
        'decimalpoints' => 2,
        'questiondecimalpoints' => -1,
        'questionsperpage' => 1,
        'navmethod' => 'free',
        'shuffleanswers' => 1,
        'preferredbehaviour' => 'immediatefeedback',
        'grade' => 0.0,
        'gradepass' => 0.0,
        'quizpassword' => '',
        'subnet' => '',
        'browsersecurity' => '-',
        'completion' => 0,
        'attemptduring' => 1,
        'correctnessduring' => 1,
        'maxmarksduring' => 1,
        'marksduring' => 1,
        'specificfeedbackduring' => 1,
        'generalfeedbackduring' => 1,
        'rightanswerduring' => 1,
        'overallfeedbackduring' => 0,
        'attemptimmediately' => 1,
        'correctnessimmediately' => 1,
        'maxmarksimmediately' => 1,
        'marksimmediately' => 1,
        'specificfeedbackimmediately' => 1,
        'generalfeedbackimmediately' => 1,
        'rightanswerimmediately' => 1,
        'overallfeedbackimmediately' => 1,
        'attemptopen' => 1,
        'correctnessopen' => 1,
        'maxmarksopen' => 1,
        'marksopen' => 1,
        'specificfeedbackopen' => 1,
        'generalfeedbackopen' => 1,
        'rightansweropen' => 1,
        'overallfeedbackopen' => 1,
        'attemptclosed' => 1,
        'correctnessclosed' => 1,
        'maxmarksclosed' => 1,
        'marksclosed' => 1,
        'specificfeedbackclosed' => 1,
        'generalfeedbackclosed' => 1,
        'rightanswerclosed' => 1,
        'overallfeedbackclosed' => 1,
    ];

    $cm = polarita_upsert_module(
        $course,
        'quiz',
        "{$shortname}-PRACTICE",
        'Cvičný test (neomezené procvičování s vysvětlením)',
        $practiceOptions
    );
    $practice = $DB->get_record('quiz', ['id' => $cm->instance], '*', MUST_EXIST);
    $practice->cmid = (int)$cm->id;

    $existingSlots = $DB->get_records('quiz_slots', ['quizid' => $practice->id], 'slot ASC');
    $hasAttempts = $DB->record_exists('quiz_attempts', ['quiz' => $practice->id, 'preview' => 0]);
    if (count($existingSlots) !== $practiceCount && !$hasAttempts) {
        $quizObjForEdit = \mod_quiz\quiz_settings::create((int)$practice->id);
        $structure = $quizObjForEdit->get_structure();
        foreach (array_reverse(array_values($existingSlots)) as $slotRow) {
            $structure->remove_slot((int)$slotRow->slot);
        }
        $planByCategory = polarita_plan_random_counts_by_category($quizData['categories'], $byCategory, $practiceCount);
        foreach ($planByCategory as $catCode => $drawCount) {
            if ($drawCount <= 0) {
                continue;
            }
            $firstItem = $byCategory[$catCode][0] ?? null;
            if (!$firstItem || empty($firstItem['entryid'])) {
                continue;
            }
            $catRow = $DB->get_record_sql(
                "SELECT qc.id, qc.contextid
                   FROM {question_categories} qc
                   JOIN {question_bank_entries} qbe ON qbe.questioncategoryid = qc.id
                  WHERE qbe.id = :entryid",
                ['entryid' => (int)$firstItem['entryid']],
                MUST_EXIST
            );
            $quizObjStep = \mod_quiz\quiz_settings::create((int)$practice->id);
            polarita_add_random_slots_for_category(
                $quizObjStep,
                $practice,
                (int)$catRow->id,
                (int)$catRow->contextid,
                $drawCount
            );
        }
        if (function_exists('quiz_repaginate_questions')) {
            quiz_repaginate_questions((int)$practice->id, 1);
        }
        quiz_delete_previews($practice);
    }

    foreach ($DB->get_records('quiz_sections', ['quizid' => $practice->id]) as $sectionRow) {
        if ((int)$sectionRow->shufflequestions !== 1) {
            $DB->set_field('quiz_sections', 'shufflequestions', 1, ['id' => $sectionRow->id]);
        }
    }

    $quizObj = \mod_quiz\quiz_settings::create((int)$practice->id);
    $calculator = $quizObj->get_grade_calculator();
    $calculator->recompute_quiz_sumgrades();
    $calculator->update_quiz_maximum_grade(0.0);

    // Ujisti se, ze cvicny test zustava nehodnoceny (GRADE_TYPE_NONE) a neovlivni branu dokladu.
    $practiceGradeItem = grade_item::fetch([
        'courseid' => $course->id,
        'itemtype' => 'mod',
        'itemmodule' => 'quiz',
        'iteminstance' => $practice->id,
        'itemnumber' => 0,
    ]);
    if ($practiceGradeItem && (int)$practiceGradeItem->gradetype !== GRADE_TYPE_NONE) {
        $practiceGradeItem->gradetype = GRADE_TYPE_NONE;
        $practiceGradeItem->grademax = 0.0;
        $practiceGradeItem->update();
    }

    return $DB->get_record('quiz', ['id' => $practice->id], '*', MUST_EXIST);
}

/**
 * Idempotentne vytvori nebo aktualizuje mod_offlinequiz (2 odlisne skupiny A/B, PDF archy, manifest pro garanta, grade_item a completion).
 */
function polarita_ensure_offlinequiz(
    stdClass $course,
    string $shortname,
    array $offlineData,
    array $byCategory,
    float $passingPct = 80.0,
    array $catalogGovernance = [],
    array $termCodes = [],
    array $catalogMetaByCode = []
): stdClass {
    global $DB;

    $cmIdnumber = "{$shortname}-OFFLINE";
    $existingCm = $DB->get_record('course_modules', ['course' => $course->id, 'idnumber' => $cmIdnumber]);
    $passingInt = (int)round($passingPct);
    $catalogVersion = (string)($catalogGovernance['verze'] ?? '2027-01-r2');

    $targetCount = (int)$offlineData['question_count'];
    $selection = polarita_select_offline_variants(
        $shortname,
        $offlineData['categories'],
        $byCategory,
        $targetCount,
        $catalogVersion
    );
    $variantAItems = $selection['variant_a'];
    $variantBItems = $selection['variant_b'];
    $overlapCount = (int)$selection['overlap_count'];
    $variantA = array_map(static fn(array $item): int => (int)$item['questionid'], $variantAItems);
    $variantB = array_map(static fn(array $item): int => (int)$item['questionid'], $variantBItems);

    $offlineIntroHtml = <<<HTML
<div class="polarita-prezencni-pokyny">
  <p><strong>Prezenční komisionální zkouška:</strong> Součástí programu je prezenční písemný test (odlišné varianty arch A a arch B) a ústní přezkoušení před 3člennou zkušební komisí Polarita s.r.o.</p>
  <p>Podmínkou splnění prezenční části je dosažení alespoň <strong>{$passingInt} %</strong> a vyhovující výsledek komisionální zkoušky. Výsledek do Moodle zaznamenává pověřený člen zkušební komise.</p>
  <p><small>Verze sady otázek pro kontrolu garanta: <code>{$catalogVersion}</code> (odlišné sady A/B, společných otázek: {$overlapCount}).</small></p>
</div>
HTML;

    if (!$existingCm) {
        $cm = polarita_upsert_module($course, 'offlinequiz', $cmIdnumber, (string)$offlineData['name'], [
            'section' => 2,
            'visible' => 1,
            'introeditor' => ['text' => $offlineIntroHtml, 'format' => FORMAT_HTML, 'itemid' => 0],
            'showdescription' => 1,
            'groupmode' => NOGROUPS,
            'numgroups' => 2,
            'grade' => 100.0,
            'gradepass' => $passingPct,
            'completion' => 2,
            'completionusegrade' => 1,
            'completionpassgrade' => 1,
            'pdfintro' => '',
            'timeopen' => 0,
            'timeclose' => 0,
            'time' => 0,
            'decimalpoints' => 2,
            'questionsperpage' => 0,
            'shufflequestions' => 0,
            'shuffleanswers' => 0,
            'papergray' => 670,
            'fontsize' => 10,
            'fileformat' => 0,
            'pdffont' => 'freesans',
            'participantsusage' => 1,
        ]);
    } else {
        $cm = get_coursemodule_from_id('offlinequiz', $existingCm->id, $course->id, false, MUST_EXIST);
        $existingQuiz = $DB->get_record('offlinequiz', ['id' => $cm->instance], '*', MUST_EXIST);
        if (!$existingQuiz->docscreated) {
            $cm = polarita_upsert_module($course, 'offlinequiz', $cmIdnumber, (string)$offlineData['name'], [
                'section' => 2,
                'visible' => 1,
                'introeditor' => ['text' => $offlineIntroHtml, 'format' => FORMAT_HTML, 'itemid' => 0],
                'showdescription' => 1,
                'groupmode' => NOGROUPS,
                'numgroups' => 2,
                'grade' => 100.0,
                'gradepass' => $passingPct,
                'completion' => 2,
                'completionusegrade' => 1,
                'completionpassgrade' => 1,
            ]);
        } else {
            $updatedFields = false;
            if ($existingQuiz->name !== (string)$offlineData['name']) {
                $DB->set_field('offlinequiz', 'name', (string)$offlineData['name'], ['id' => $existingQuiz->id]);
                $updatedFields = true;
            }
            if ((string)$existingQuiz->intro !== $offlineIntroHtml || (int)$existingQuiz->introformat !== FORMAT_HTML) {
                $DB->set_field('offlinequiz', 'intro', $offlineIntroHtml, ['id' => $existingQuiz->id]);
                $DB->set_field('offlinequiz', 'introformat', FORMAT_HTML, ['id' => $existingQuiz->id]);
                $updatedFields = true;
            }
            if ((int)$cm->showdescription !== 1) {
                $DB->set_field('course_modules', 'showdescription', 1, ['id' => $cm->id]);
                $updatedFields = true;
            }
            if ((int)$cm->completion !== 2 || (int)($cm->completiongradeitemnumber ?? -1) !== 0 || (int)($cm->completionpassgrade ?? 0) !== 1) {
                $DB->set_field('course_modules', 'completion', 2, ['id' => $cm->id]);
                $DB->set_field('course_modules', 'completiongradeitemnumber', 0, ['id' => $cm->id]);
                $DB->set_field('course_modules', 'completionpassgrade', 1, ['id' => $cm->id]);
                $updatedFields = true;
            }
            if ($updatedFields) {
                rebuild_course_cache((int)$course->id, true);
            }
        }
    }

    $quiz = $DB->get_record('offlinequiz', ['id' => $cm->instance], '*', MUST_EXIST);
    $quiz->cmid = (int)$cm->id;
    $modulecontext = context_module::instance($cm->id);

    $groupA = offlinequiz_get_group($quiz, 1);
    $groupB = offlinequiz_get_group($quiz, 2);
    $existingA = array_map('intval', offlinequiz_get_group_question_ids($quiz, $groupA->id));
    $existingB = array_map('intval', offlinequiz_get_group_question_ids($quiz, $groupB->id));
    $hasResults = $DB->record_exists('offlinequiz_results', ['offlinequizid' => $quiz->id]);

    $candidateManifest = polarita_build_offline_sheet_manifest(
        $shortname,
        (int)$quiz->id,
        $variantAItems,
        $variantBItems,
        $overlapCount,
        $catalogGovernance,
        [
            'group_a_id' => (int)$groupA->id,
            'group_b_id' => (int)$groupB->id,
            'term_codes' => $termCodes,
            'locked_by_results' => $hasResults,
        ],
        $catalogMetaByCode
    );
    $candidateManifestHash = (string)$candidateManifest['manifest_sha256'];

    // Idempotentni rozhodnuti o prestavbe archu: pri shode otazek A/B a hotovych PDF se radky v DB NIKDY neprepisuji!
    $needsSheetRebuild = (
        $existingA !== $variantA
        || $existingB !== $variantB
        || !$quiz->docscreated
    );
    $sheetsRebuilt = false;

    if ($needsSheetRebuild && !$hasResults) {
        $sheetsRebuilt = true;
        // Bezpecne obnov obe varianty A/B na aktualni verze otazek a vygeneruj ciste PDF archy.
        get_file_storage()->delete_area_files($modulecontext->id, 'mod_offlinequiz', 'pdfs');
        $DB->delete_records('offlinequiz_group_questions', ['offlinequizid' => $quiz->id]);
        foreach ([$groupA, $groupB] as $grp) {
            $grp->templateusageid = 0;
            $grp->questionfilename = null;
            $grp->answerfilename = null;
            $grp->correctionfilename = null;
            $grp->sumgrades = 0;
            $DB->update_record('offlinequiz_groups', $grp);
        }
        $DB->set_field('offlinequiz', 'docscreated', 0, ['id' => $quiz->id]);
        $quiz->docscreated = 0;

        foreach ([1 => $variantA, 2 => $variantB] as $variant => $questions) {
            $group = offlinequiz_get_group($quiz, $variant);
            $quiz->groupid = $group->id;
            foreach ($questions as $qid) {
                if (!offlinequiz_add_offlinequiz_question($qid, $quiz)) {
                    throw new RuntimeException("Otazku {$qid} nelze priradit do offline varianty {$variant}.");
                }
            }
            offlinequiz_update_sumgrades($quiz, $group->id);
        }
    }

    if (!$quiz->docscreated) {
        foreach ([1, 2] as $variant) {
            $group = offlinequiz_get_group($quiz, $variant);
            $quiz->groupid = $group->id;
            $usage = offlinequiz_get_group_template_usage($quiz, $group, $modulecontext);
            $group->questionfilename = offlinequiz_create_pdf_question($usage, $quiz, $group, $course->id, $modulecontext)->get_filename();
            $group->answerfilename = offlinequiz_create_pdf_answer(
                offlinequiz_get_maxanswers($quiz, [$group]),
                $usage,
                $quiz,
                $group,
                $course->id,
                $modulecontext
            )->get_filename();
            $group->correctionfilename = offlinequiz_create_pdf_question($usage, $quiz, $group, $course->id, $modulecontext, true)->get_filename();
            $DB->update_record('offlinequiz_groups', $group);
        }
        $DB->set_field('offlinequiz', 'id_digits', get_config('offlinequiz', 'ID_digits'), ['id' => $quiz->id]);
        $DB->set_field('offlinequiz', 'docscreated', 1, ['id' => $quiz->id]);
        \mod_offlinequiz\event\docs_created::create([
            'context' => $modulecontext,
            'other' => ['offlinequizid' => $quiz->id, 'reportname' => 'createpdfs', 'doctype' => 'PDF'],
        ])->trigger();
    }

    // Nacti skutecne zafixovane polozky obou variant A/B primo z Moodle DB (se shodnym katalogovym indexem verzi).
    $groupA = offlinequiz_get_group($quiz, 1);
    $groupB = offlinequiz_get_group($quiz, 2);
    $pinnedA = polarita_load_offline_group_items_from_db($quiz, $groupA, $catalogGovernance, $catalogMetaByCode);
    $pinnedB = polarita_load_offline_group_items_from_db($quiz, $groupB, $catalogGovernance, $catalogMetaByCode);
    $pinnedAIds = array_map(static fn(array $r): int => (int)$r['questionid'], $pinnedA);
    $pinnedBIds = array_map(static fn(array $r): int => (int)$r['questionid'], $pinnedB);
    $pinnedOverlap = count(array_intersect($pinnedAIds, $pinnedBIds));

    // Post-condition overeni: A a B jsou odlisne a bez zastaralych verzi otazek (pokud jeste neexistuji odevzdane/rozpracovane vysledky).
    if (!$hasResults) {
        if ($pinnedAIds !== $variantA || $pinnedBIds !== $variantB || $pinnedAIds === $pinnedBIds) {
            throw new RuntimeException("Prezencni archy A/B pro {$shortname} neodpovidaji aktualni odlisne sade otazek.");
        }
    }

    // Nemenný (frozen) manifest: pokud jiz existuji vysledky (i rozpracovane), NIKDY neprepisuj puvodni zmrazeny manifest novejsi verzi z banky!
    $existingFrozenRaw = (string)(get_config('polarita_akademie', "offline_manifest_by_oq_{$quiz->id}") ?: '');
    if ($existingFrozenRaw === '') {
        $existingFrozenRaw = (string)(get_config('polarita_akademie', "offline_manifest_json_{$shortname}") ?: '');
    }
    $existingFrozen = null;
    if ($existingFrozenRaw !== '') {
        $decoded = json_decode($existingFrozenRaw, true);
        if (is_array($decoded) && (int)($decoded['offlinequiz_id'] ?? 0) === (int)$quiz->id) {
            $existingFrozen = $decoded;
        }
    }

    $preservedFrozen = false;
    if ($hasResults && is_array($existingFrozen)) {
        $checkExisting = polarita_verify_frozen_manifest_matches_db($existingFrozen, $pinnedA, $pinnedB);
        if ($checkExisting['ok']) {
            // Zachovej puvodni nemenný manifest 1:1 bez jedine zmeny pozice/verze/hashe!
            $manifest = $existingFrozen;
            $preservedFrozen = true;
        }
    }

    if (!$preservedFrozen) {
        $preservedFrozenAt = is_array($existingFrozen)
            && !empty($existingFrozen['frozen_at'])
            && (($hasResults) || ((string)($existingFrozen['manifest_sha256'] ?? '') === $candidateManifestHash))
            ? (string)$existingFrozen['frozen_at']
            : gmdate('Y-m-d\TH:i:s\Z');
        $manifest = polarita_build_offline_sheet_manifest(
            $shortname,
            (int)$quiz->id,
            $pinnedA,
            $pinnedB,
            $pinnedOverlap,
            $catalogGovernance,
            [
                'group_a_id' => (int)$groupA->id,
                'group_b_id' => (int)$groupB->id,
                'term_codes' => $termCodes,
                'frozen_at' => $preservedFrozenAt,
                'locked_by_results' => $hasResults,
            ],
            $catalogMetaByCode
        );
    }

    $verifyFinal = polarita_verify_frozen_manifest_matches_db($manifest, $pinnedA, $pinnedB);
    if (!$verifyFinal['ok']) {
        throw new RuntimeException(
            "Nemenný manifest archu {$shortname} nesouhlasi s Moodle DB: " . implode('; ', $verifyFinal['mismatches'])
        );
    }
    if (!$hasResults && (string)$manifest['manifest_sha256'] !== $candidateManifestHash) {
        throw new RuntimeException(
            "Jednotny vypocet otisku archu {$shortname} se rozchazi mezi importem ({$candidateManifestHash}) a ctenim z DB ({$manifest['manifest_sha256']})."
        );
    }

    $manifestHash = (string)$manifest['manifest_sha256'];
    polarita_persist_frozen_manifest($shortname, (int)$quiz->id, $manifest, $preservedFrozen, $termCodes);

    if (!$hasResults) {
        foreach ($termCodes as $termCode) {
            $cleanTerm = preg_replace('/[^A-Za-z0-9._-]+/', '_', (string)$termCode);
            if ($cleanTerm === '') {
                continue;
            }
            $savedTermRaw = (string)(get_config('polarita_akademie', "offline_manifest_term_{$cleanTerm}") ?: '');
            $savedTerm = $savedTermRaw !== '' ? json_decode($savedTermRaw, true) : null;
            if (!is_array($savedTerm) || (string)($savedTerm['manifest_sha256'] ?? '') !== $manifestHash) {
                throw new RuntimeException("Manifest nevyuziteho terminu {$cleanTerm} neodpovida aktualnimu archu {$shortname}.");
            }
            $termVerify = polarita_verify_frozen_manifest_matches_db($savedTerm, $pinnedA, $pinnedB);
            if (!$termVerify['ok']) {
                throw new RuntimeException(
                    "Vazby nevyuziteho terminu {$cleanTerm} nesouhlasi s Moodle DB: " . implode('; ', $termVerify['mismatches'])
                );
            }
        }
    }

    if ($hasResults && $candidateManifestHash !== $manifestHash) {
        // Uloz informaci o novejsi kandidatni sade oddelene bez prepsani aktivniho zmrazeneho manifestu historicke zkousky.
        set_config(
            "offline_manifest_pending_next_{$shortname}",
            json_encode($candidateManifest, JSON_UNESCAPED_UNICODE | JSON_PRETTY_PRINT | JSON_THROW_ON_ERROR),
            'polarita_akademie'
        );
    }

    if ((float)$quiz->grade <= 0.0) {
        $DB->set_field('offlinequiz', 'grade', 100.0, ['id' => $quiz->id]);
        $quiz->grade = 100.0;
    }
    if (function_exists('offlinequiz_grade_item_update')) {
        offlinequiz_grade_item_update($quiz);
    }

    $gradeItem = grade_item::fetch([
        'courseid' => $course->id,
        'itemtype' => 'mod',
        'itemmodule' => 'offlinequiz',
        'iteminstance' => $quiz->id,
        'itemnumber' => 0,
    ]);
    if (!$gradeItem) {
        grade_update(
            'mod/offlinequiz',
            $course->id,
            'mod',
            'offlinequiz',
            $quiz->id,
            0,
            null,
            [
                'itemname' => $quiz->name,
                'gradetype' => GRADE_TYPE_VALUE,
                'grademax' => 100.0,
                'grademin' => 0.0,
                'gradepass' => $passingPct,
            ]
        );
        $gradeItem = grade_item::fetch([
            'courseid' => $course->id,
            'itemtype' => 'mod',
            'itemmodule' => 'offlinequiz',
            'iteminstance' => $quiz->id,
            'itemnumber' => 0,
        ]);
    }
    if (!$gradeItem) {
        throw new RuntimeException("Chybi grade_item pro prezencni zkousku {$shortname}-OFFLINE.");
    }
    $gMax = (float)$gradeItem->grademax > 0.0 ? (float)$gradeItem->grademax : 100.0;
    $targetGradePass = round($gMax * ($passingPct / 100.0), 2);
    $giChanged = false;
    if ((float)$gradeItem->grademax <= 0.0) {
        $gradeItem->grademax = 100.0;
        $giChanged = true;
    }
    if ((float)$gradeItem->gradepass !== $targetGradePass) {
        $gradeItem->gradepass = $targetGradePass;
        $giChanged = true;
    }
    if ($giChanged) {
        $gradeItem->update();
    }

    $resultQuiz = $DB->get_record('offlinequiz', ['id' => $quiz->id], '*', MUST_EXIST);
    $resultQuiz->cmid = (int)$cm->id;
    $resultQuiz->gradeitemid = (int)$gradeItem->id;
    $resultQuiz->sheet_manifest = [
        'course_code' => $shortname,
        'catalog_version' => (string)($manifest['catalog_version'] ?? $catalogVersion),
        'overlap_count' => (int)($manifest['overlap_count'] ?? $pinnedOverlap),
        'variant_a_count' => count($manifest['variant_a'] ?? []),
        'variant_b_count' => count($manifest['variant_b'] ?? []),
        'variant_a_hash' => (string)$manifest['variant_a_hash'],
        'variant_b_hash' => (string)$manifest['variant_b_hash'],
        'manifest_sha256' => $manifestHash,
        'manifest_id' => (string)($manifest['manifest_id'] ?? ''),
        'immutable' => true,
        'frozen' => true,
        'locked_by_results' => $hasResults,
        'preserved_frozen' => $preservedFrozen,
        'sheets_rebuilt' => $sheetsRebuilt,
    ];
    return $resultQuiz;
}

/**
 * Formatuje mistni cas terminu zkousky (Europe/Prague) z ISO zacatku (napr. 09:00 CET nebo 13:00 CET).
 */
function polarita_format_exam_time_label(string $startIso, string $fallback = '09:00 CET'): string {
    if (trim($startIso) === '') {
        return $fallback;
    }
    try {
        $dt = (new DateTimeImmutable($startIso))->setTimezone(new DateTimeZone('Europe/Prague'));
        return $dt->format('H:i T');
    } catch (Throwable $e) {
        return $fallback;
    }
}

/**
 * Odvodi kanonicke stabilni ID terminu shodne s ERP (EXAM-E2A-YYYY-MM-DD / EXAM-VED-YYYY-MM-DD).
 */
function polarita_canonical_exam_term_id(string $shortname, string $dateLabel, string $fallbackCode = ''): string {
    $normCourse = strtoupper(trim($shortname));
    if (preg_match('/^\d{4}-\d{2}-\d{2}$/', trim($dateLabel))) {
        if ($normCourse === 'AKAD-E2A-ELEKTRO') {
            return 'EXAM-E2A-' . trim($dateLabel);
        }
        if ($normCourse === 'AKAD-E2A-VEDOUCI') {
            return 'EXAM-VED-' . trim($dateLabel);
        }
    }
    if ($fallbackCode !== '') {
        return strtoupper(trim($fallbackCode));
    }
    return "EXAM-{$normCourse}-" . trim($dateLabel);
}

/**
 * Normalizuje stavajici ci historicke externi UID udalosti v Moodle na jednotne kanonicke UID ERP.
 */
function polarita_canonical_exam_external_uid(string $rawUid): string {
    $clean = trim($rawUid);
    if ($clean === '') {
        return '';
    }
    if (preg_match('/^polarita-exam:(?:AKAD-E2A-ELEKTRO|AKAD-E2A-VEDOUCI):TERM-(E2A-EL|E2A-VED)-(\d{4}-\d{2}-\d{2})$/i', $clean, $m)) {
        $pref = strtoupper($m[1]) === 'E2A-VED' ? 'VED' : 'E2A';
        return "polarita-exam:EXAM-{$pref}-{$m[2]}";
    }
    if (preg_match('/^polarita-exam:(?:AKAD-E2A-ELEKTRO|AKAD-E2A-VEDOUCI):(EXAM-(?:E2A|VED)-\d{4}-\d{2}-\d{2})$/i', $clean, $m)) {
        return 'polarita-exam:' . strtoupper($m[1]);
    }
    return $clean;
}

/**
 * Vychozi publikovane terminy prezencnich komisionalnich zkousek od ledna 2027 (CET, kapacita 12, nahradnici).
 *
 * @return list<array<string, mixed>>
 */
function polarita_default_exam_dates_2027(string $shortname = ''): array {
    $prefix = match ($shortname) {
        'AKAD-E2A-ELEKTRO' => 'TERM-E2A-EL',
        'AKAD-E2A-VEDOUCI' => 'TERM-E2A-VED',
        default => ($shortname !== '' ? ('TERM-' . $shortname) : 'TERM'),
    };
    $dates = ['2027-01-14', '2027-01-28', '2027-02-11', '2027-02-25'];
    $rows = [];
    foreach ($dates as $d) {
        $code = "{$prefix}-{$d}";
        $termId = polarita_canonical_exam_term_id($shortname, $d, $code);
        $rows[] = [
            'term_id' => $termId,
            'external_uid' => "polarita-exam:{$termId}",
            'code' => $code,
            'date' => $d,
            'start_iso' => "{$d}T09:00:00+01:00",
            'duration_minutes' => 180,
            'capacity' => 12,
            'waitlist_enabled' => true,
            'location' => 'Školicí středisko Polarita s.r.o. (pobočka CZ-101)',
        ];
    }
    return $rows;
}

/**
 * Idempotentne publikuje konkretni terminy prezencnich zkousek od ledna 2027 do kurzoveho kalendare Moodle.
 * Pouziva jednotne stabilni ERP term_id a external_uid (polarita-exam:EXAM-...), migruje starsi UID in-place
 * a odstranuje zrusene terminy.
 */
function polarita_ensure_exam_calendar_events(stdClass $course, array $courseData): int {
    global $DB, $USER;

    $shortname = (string)$courseData['code'];
    $courseName = (string)$courseData['name'];
    $examDates = !empty($courseData['exam_dates']) && is_array($courseData['exam_dates'])
        ? array_values($courseData['exam_dates'])
        : polarita_default_exam_dates_2027($shortname);

    $esc = static fn(string $text): string => htmlspecialchars($text, ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8');
    $minStartTs = strtotime('2027-01-01T00:00:00+01:00');
    $readyCount = 0;
    $activeEventIds = [];

    foreach ($examDates as $slot) {
        $startIso = (string)($slot['start_iso'] ?? '');
        $timestart = strtotime($startIso);
        if ($timestart === false || $timestart < $minStartTs) {
            throw new RuntimeException("Neplatny termin prezencni zkousky pro {$shortname}: {$startIso}");
        }
        $durationMinutes = max(60, (int)($slot['duration_minutes'] ?? 180));
        $capacity = max(1, (int)($slot['capacity'] ?? 12));
        $location = (string)($slot['location'] ?? 'Školicí středisko Polarita s.r.o. (pobočka CZ-101)');
        $dateLabel = (string)($slot['date'] ?? date('Y-m-d', $timestart));
        $timeLabel = polarita_format_exam_time_label($startIso);
        $termCode = (string)($slot['code'] ?? ("TERM-{$shortname}-{$dateLabel}"));
        $termId = trim((string)($slot['term_id'] ?? '')) !== ''
            ? trim((string)$slot['term_id'])
            : polarita_canonical_exam_term_id($shortname, $dateLabel, $termCode);
        $eventUuid = trim((string)($slot['external_uid'] ?? '')) !== ''
            ? polarita_canonical_exam_external_uid((string)$slot['external_uid'])
            : "polarita-exam:{$termId}";
        $legacyEventUuid = "polarita-exam:{$shortname}:{$termCode}";

        $eventName = "Prezenční komisionální zkouška — {$shortname} ({$dateLabel}, {$timeLabel})";
        $descHtml = '<div class="polarita-kalendar-termin" '
            . 'data-polarita-term-id="' . $esc($termId) . '" '
            . 'data-polarita-external-uid="' . $esc($eventUuid) . '" '
            . 'data-polarita-course-code="' . $esc($shortname) . '">'
            . '<p><strong>Program:</strong> ' . $esc($courseName) . ' (<code>' . $esc($shortname) . '</code>)</p>'
            . '<p><strong>Termín a čas:</strong> ' . $esc($dateLabel) . ', ' . $esc($timeLabel) . ' (trvání ' . $durationMinutes . ' minut — písemný test arch A/B + ústní přezkoušení před 3člennou komisí Polarita s.r.o., stabilní ID <code>' . $esc($termId) . '</code>, kód termínu <code>' . $esc($termCode) . '</code>).</p>'
            . '<p><strong>Místo konání:</strong> ' . $esc($location) . '</p>'
            . '<p><strong>Kapacita:</strong> ' . $capacity . ' účastníků. Po naplnění kapacity se uplatňuje seznam <strong>náhradníků (waitlist)</strong> — při uvolnění místa nebo vypsání doplňkového termínu vás studijní oddělení neprodleně kontaktuje.</p>'
            . '<p><strong>Rezervace a potvrzení účasti:</strong> Po složení online testu (&ge; 80 %) potvrďte zvolený termín studijnímu oddělení na <a href="tel:+420217217314">+420 217 217 314</a> nebo <a href="mailto:info@polarita.cz">info@polarita.cz</a> (uveďte číslo objednávky a ID termínu <code>' . $esc($termId) . '</code> / <code>' . $esc($termCode) . '</code>).</p>'
            . '</div>';

        $eventPayload = (object)[
            'name' => $eventName,
            'description' => $descHtml,
            'format' => FORMAT_HTML,
            'courseid' => (int)$course->id,
            'groupid' => 0,
            'userid' => (int)($USER->id ?? 2),
            'modulename' => '',
            'instance' => 0,
            'eventtype' => 'course',
            'type' => defined('CALENDAR_EVENT_TYPE_STANDARD') ? CALENDAR_EVENT_TYPE_STANDARD : 0,
            'timestart' => $timestart,
            'timeduration' => $durationMinutes * 60,
            'visible' => 1,
            'location' => $location,
            'uuid' => $eventUuid,
        ];

        // Primarni parovani podle sjednoceneho ERP external_uid (uuid), zalozni in-place migrace starsiho UID nebo bez uuid.
        $existing = $DB->get_record('event', [
            'courseid' => (int)$course->id,
            'eventtype' => 'course',
            'modulename' => '',
            'uuid' => $eventUuid,
        ]);
        if (!$existing && $legacyEventUuid !== $eventUuid) {
            $existing = $DB->get_record('event', [
                'courseid' => (int)$course->id,
                'eventtype' => 'course',
                'modulename' => '',
                'uuid' => $legacyEventUuid,
            ]);
        }
        if (!$existing) {
            $existing = $DB->get_record('event', [
                'courseid' => (int)$course->id,
                'eventtype' => 'course',
                'modulename' => '',
                'uuid' => '',
                'timestart' => $timestart,
            ]);
        }

        if ($existing) {
            $calEvent = calendar_event::load((int)$existing->id);
            $calEvent->update($eventPayload, false);
            $DB->set_field('event', 'uuid', $eventUuid, ['id' => (int)$existing->id]);
            $activeEventIds[(int)$existing->id] = true;
        } else {
            $created = calendar_event::create($eventPayload, false);
            if (!empty($created->id)) {
                $DB->set_field('event', 'uuid', $eventUuid, ['id' => (int)$created->id]);
                $activeEventIds[(int)$created->id] = true;
            }
        }
        $readyCount++;
    }

    // Odstran zrusene nebo duplicitni Polarita terminy tohoto kurzu, ktere uz nejsou v exam_dates.
    $managedEvents = $DB->get_records_select(
        'event',
        "courseid = :courseid AND eventtype = 'course' AND modulename = '' AND (uuid LIKE :prefix OR uuid LIKE :canonicalprefix OR description LIKE :marker)",
        [
            'courseid' => (int)$course->id,
            'prefix' => "polarita-exam:{$shortname}:%",
            'canonicalprefix' => 'polarita-exam:EXAM-%',
            'marker' => '%polarita-kalendar-termin%',
        ]
    );
    foreach ($managedEvents as $ev) {
        if (!isset($activeEventIds[(int)$ev->id])) {
            $obsolete = calendar_event::load((int)$ev->id);
            $obsolete->delete(false);
        }
    }

    $verifiedEvents = (int)$DB->count_records_select(
        'event',
        "courseid = :courseid AND eventtype = 'course' AND timestart >= :minstart AND visible = 1",
        ['courseid' => (int)$course->id, 'minstart' => $minStartTs]
    );
    if ($verifiedEvents !== count($examDates)) {
        throw new RuntimeException(
            "Kalendar kurzu {$shortname} nema presny pocet publikovanych terminu od ledna 2027 (overeno {$verifiedEvents}, pozadovano " . count($examDates) . ")."
        );
    }

    return $readyCount;
}

/**
 * Idempotentne vytvori nebo aktualizuje mezistupen po online testu (>= 80 %) pro kurzy s prezencni zkouskou.
 */
function polarita_ensure_online_prep_confirmation(stdClass $course, array $courseData, stdClass $quiz): stdClass {
    global $DB;

    $shortname = (string)$courseData['code'];
    $passingPct = (float)$courseData['quiz']['passing_grade_pct'];
    $passingInt = (int)round($passingPct);
    $esc = static fn(string $text): string => htmlspecialchars($text, ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8');
    $moduleTitle = (string)($courseData['online_prep_confirmation_title']
        ?? 'Potvrzení o absolvování online přípravy a výběr termínu prezenční zkoušky');
    $certTitle = $esc((string)$courseData['certificate_title']);
    $courseName = $esc((string)$courseData['name']);

    $quizGradeItemId = (int)$DB->get_field('grade_items', 'id', [
        'courseid' => $course->id,
        'itemtype' => 'mod',
        'itemmodule' => 'quiz',
        'iteminstance' => $quiz->id,
        'itemnumber' => 0,
    ], MUST_EXIST);

    $condition = [
        'op' => '&',
        'c' => [
            ['type' => 'grade', 'id' => $quizGradeItemId, 'min' => $passingPct],
        ],
        'showc' => [true],
    ];

    $examDates = !empty($courseData['exam_dates']) && is_array($courseData['exam_dates'])
        ? array_values($courseData['exam_dates'])
        : polarita_default_exam_dates_2027($shortname);
    $dateRowsHtml = '';
    foreach ($examDates as $slot) {
        $dCode = $esc((string)($slot['code'] ?? ''));
        $dDate = $esc((string)($slot['date'] ?? ''));
        $dTime = $esc(polarita_format_exam_time_label((string)($slot['start_iso'] ?? '')));
        $dCap = (int)($slot['capacity'] ?? 12);
        $dLoc = $esc((string)($slot['location'] ?? 'Školicí středisko Polarita s.r.o. (pobočka CZ-101)'));
        $dateRowsHtml .= "      <tr><td><code>{$dCode}</code></td><td>{$dDate}, {$dTime}</td><td>{$dCap} míst (+ náhradníci / waitlist)</td><td>{$dLoc}</td></tr>\n";
    }

    $html = <<<HTML
<div class="polarita-online-priprava-potvrzeni">
  <h3>Potvrzení o absolvování online přípravy</h3>
  <p>Gratulujeme! Úspěšně jste splnil(a) online přípravný test v programu <strong>{$courseName}</strong> (kód <code>{$shortname}</code>) s výsledkem alespoň <strong>{$passingInt} %</strong>.</p>
  <p><strong>Důležité upozornění:</strong> Toto potvrzení dokládá dokončení online přípravné části a <strong>nenahrazuje konečný doklad o složení zkoušky</strong> odborné způsobilosti v elektrotechnice.</p>
  <h4>Vypsané termíny prezenčních komisionálních zkoušek od ledna 2027</h4>
  <p>Aktuální termíny jsou zveřejněny také přímo v <strong>kalendáři tohoto kurzu</strong>. Při naplnění kapacity 12 účastníků vedeme pořadník náhradníků (waitlist) s přednostním zařazením.</p>
  <table>
    <thead>
      <tr><th>Kód termínu</th><th>Datum a čas</th><th>Kapacita</th><th>Místo konání</th></tr>
    </thead>
    <tbody>
{$dateRowsHtml}    </tbody>
  </table>
  <h4>Jak vybrat termín prezenční komisionální zkoušky</h4>
  <ol>
    <li>Připravte si číslo své objednávky, doklad o ukončeném elektrotechnickém vzdělání, potvrzení o odborné praxi a platný lékařský posudek o zdravotní způsobilosti.</li>
    <li>Pro rezervaci vybraného termínu prezenční komisionální zkoušky (zahrnuté v ceně kurzu) kontaktujte studijní oddělení Akademie Polarita na telefonu <a href="tel:+420217217314">+420 217 217 314</a> nebo e-mailu <a href="mailto:info@polarita.cz">info@polarita.cz</a> (uveďte kód kurzu <code>{$shortname}</code>, kód termínu a číslo objednávky).</li>
    <li>Prezenční zkouška probíhá před 3člennou zkušební komisí (písemný test arch A/B + ústní přezkoušení).</li>
    <li>V sekci <em>Osvědčení</em> se po zaznamenání vyhovujícího výsledku prezenční komisionální zkoušky (min. {$passingInt} % a splnění prezenčního modulu) odemkne stažení PDF <strong>„{$certTitle}“</strong> — toto PDF slouží výhradně jako <strong>informativní náhled a potvrzení výsledku z e-learningu a nenahrazuje podepsaný originál osvědčení od zkušební komise</strong>. Podepsaný originál dokladu o odborné způsobilosti se všemi náležitostmi vystavuje a předává zkušební komise / studijní oddělení Polarita s.r.o.; tříletá platnost se počítá vždy od <strong>data prvního vydání originálu dokladu</strong> (dotisk ani stažení informativního PDF platnost neposouvá) a veřejné QR ověření kontroluje aktuální platnost, případnou expiraci i živý výsledek v Moodle.</li>
  </ol>
</div>
HTML;

    $cm = polarita_upsert_module($course, 'page', "{$shortname}-ONLINE-PREP", $moduleTitle, [
        'section' => 3,
        'visible' => 1,
        'display' => RESOURCELIB_DISPLAY_AUTO,
        'printintro' => 0,
        'printlastmodified' => 0,
        'contentformat' => FORMAT_HTML,
        'content' => $html,
        'page' => ['text' => $html, 'format' => FORMAT_HTML, 'itemid' => 0],
        'completion' => 2,
        'completionview' => 1,
        'availabilityconditionsjson' => json_encode($condition, JSON_THROW_ON_ERROR),
    ]);

    if (json_decode($cm->availability ?? 'null', true) != $condition) {
        throw new RuntimeException("Potvrzeni online pripravy {$shortname}-ONLINE-PREP nema nastavenou podminku {$passingPct} % z online testu.");
    }

    return $cm;
}

/**
 * Sestavi seznam prvku sablony customcert podle typu kurzu (E2A/Vedouci, Poucena, Trenazer RT).
 *
 * U kurzu E2A/Vedouci je studentske PDF z Moodle vedome vydavano jako INFORMATIVNI potvrzeni bez
 * prazdne podpisove linky a bez vagniho udaje o trvani platnosti; pole zakonnych nalezitosti
 * (presne datum platnost_do, predseda_komise a kvalifikovany Podpis předsedy komise) nese
 * vyhradne podepsany original osvedceni vystaveny zkusebni komisi / studijnim oddelenim Polarita s.r.o.
 * Na verejnou QR overovaci stranku se nepridavaji zadne citlive osobni udaje.
 *
 * @return list<array{0: string, 1: string, 2: string, 3: int, 4: int}>
 */
function polarita_build_certificate_layout(array $courseData, string $shortname, string $certTitle, bool $requiresInPerson): array {
    $qualType = (string)($courseData['qualification_type'] ?? '');
    $courseName = (string)$courseData['name'];

    if ($requiresInPerson) {
        $qualDetail = $qualType === 'vedouci'
            ? 'Odborná kvalifikace: Vedoucí elektrotechnik — rozsah E2A (zařízení do 1000 V AC / 1500 V DC bez nebezpečí výbuchu)'
            : 'Odborná kvalifikace: Elektrotechnik — rozsah E2A (zařízení do 1000 V AC / 1500 V DC bez nebezpečí výbuchu)';

        return [
            ['Vydavatel', 'text', 'Polarita s.r.o. · IČO 14180324 · Elektro Akademie Polarita', 16, 11],
            ['Název osvědčení', 'text', 'INFORMATIVNÍ POTVRZENÍ O ABSOLVOVÁNÍ E-LEARNINGU A VÝSLEDKU PŘEZKOUŠENÍ (NENAHRAZUJE PODEPSANÝ ORIGINÁL OSVĚDČENÍ)', 28, 12],
            ['Program', 'text', $certTitle, 48, 13],
            ['Potvrzení', 'text', 'Toto informativní potvrzení dokládá, že', 60, 11],
            ['Jméno absolventa', 'studentname', '', 70, 17],
            ['Kurz', 'text', 'splnil(a) online přípravu a prezenční přezkoušení v programu: ' . $courseName, 86, 11],
            ['Odborná kvalifikace', 'text', $qualDetail, 100, 10],
            ['Kód programu', 'text', 'Kód programu: ' . $shortname . ' · Forma: online příprava + prezenční komisionální zkouška', 112, 10],
            ['Popisek data vydání', 'text', 'Datum vydání informativního PDF (tříletá platnost se počítá od data prvního vydání originálu dokladu v QR ověření):', 124, 9],
            ['Datum vydání', 'date', '', 132, 11],
            ['Upozornění k originálu', 'text', 'Upozornění: Tento výstup z portálu Elektro Akademie Polarita slouží výhradně jako informativní náhled a potvrzení z e-learningu a nenahrazuje podepsaný originál dokladu o odborné způsobilosti. Podepsaný originál osvědčení se všemi náležitostmi (včetně data zkoušky, přesného data konce platnosti a kvalifikovaného podpisu předsedy komise) vystavuje a předává zkušební komise / studijní oddělení Polarita s.r.o. (info@polarita.cz, +420 217 217 314).', 145, 9],
            ['Zkušební komise', 'text', 'Zkušební komise Polarita s.r.o.: předseda Václav Šercl, členové Martin Pokorný a Lukáš Král', 179, 9],
            ['Popisek ověřovacího kódu', 'text', 'Ověřovací kód informativního potvrzení (veřejné QR ověření bez citlivých osobních údajů):', 194, 9],
            ['Ověřovací kód', 'code', '', 201, 10],
            ['Ověření QR kódem', 'qrcode', '', 214, 0],
        ];
    }

    if ($qualType === 'pouceni') {
        $poucenaTitle = 'Potvrzení o absolvování obecné online přípravy osoby poučené';
        return [
            ['Vydavatel', 'text', 'Polarita s.r.o. · IČO 14180324 · Elektro Akademie Polarita', 18, 11],
            ['Název osvědčení', 'text', $poucenaTitle, 32, 16],
            ['Potvrzení', 'text', 'Toto potvrzení dokládá, že', 52, 11],
            ['Jméno absolventa', 'studentname', '', 62, 17],
            ['Kurz', 'text', 'úspěšně absolvoval(a) obecnou online přípravu a test (min. 80 %) v programu: ' . $courseName, 78, 12],
            ['Kód programu', 'text', 'Kód programu: ' . $shortname . ' · Rozsah: obecná teoretická část bezpečnosti práce a první pomoci', 94, 10],
            ['Upozornění k zápisu o poučení', 'text', 'Zákonný zápis o poučení pro konkrétní pracoviště dokončuje zaměstnavatel doplněním: (1) specifikace pracoviště a zařízení, (2) individuálního rozsahu činností, (3) ověření pověřenou znalou osobou, (4) lhůty opakování a (5) podpisů obou osob.', 108, 10],
            ['Doplňovací pole zaměstnavatele', 'text', 'Pracoviště / zařízení: ____________________________   Individuální rozsah a lhůta opakování: ________________', 142, 9],
            ['Podpisy k zápisu o poučení', 'text', 'Podpis poučené osoby: ______________________   Ověřil (pověřená znalá osoba, podpis): ______________________', 156, 9],
            ['Popisek data vydání', 'text', 'Datum vydání potvrzení online přípravy:', 174, 10],
            ['Datum vydání', 'date', '', 181, 11],
            ['Popisek ověřovacího kódu', 'text', 'Ověřovací kód potvrzení:', 198, 10],
            ['Ověřovací kód', 'code', '', 205, 10],
            ['Ověření QR kódem', 'qrcode', '', 220, 0],
        ];
    }

    return [
        ['Vydavatel', 'text', 'Polarita s.r.o. · IČO 14180324 · Elektro Akademie Polarita', 20, 11],
        ['Název osvědčení', 'text', $certTitle, 36, 18],
        ['Potvrzení', 'text', 'Toto potvrzení dokládá, že', 58, 11],
        ['Jméno absolventa', 'studentname', '', 68, 17],
        ['Kurz', 'text', 'úspěšně absolvoval(a) cvičný test v programu: ' . $courseName, 86, 12],
        ['Upozornění RT', 'text', 'Upozornění: Toto potvrzení dokládá absolvování přípravného trenažéru a nenahrazuje úřední zkoušku ani pětileté osvědčení revizního technika (TIČR).', 104, 10],
        ['Kód programu', 'text', 'Kód programu: ' . $shortname, 124, 10],
        ['Popisek data vydání', 'text', 'Datum vydání:', 138, 10],
        ['Datum vydání', 'date', '', 145, 11],
        ['Popisek ověřovacího kódu', 'text', 'Ověřovací kód potvrzení:', 164, 10],
        ['Ověřovací kód', 'code', '', 171, 10],
        ['Ověření QR kódem', 'qrcode', '', 188, 0],
    ];
}

/**
 * Idempotentne vytvori nebo aktualizuje mod_customcert s ostrou sablonou Polarita s.r.o. a dvoustupnovou podminkou pro E2A/Vedouci.
 *
 * Opravena chyba 1. behu: $record->data se vypocte a priradi PRED volanim $factory->create() a $elements->create()
 * a ihned po vlozeni se overi neprázdnost vsech radku v tabulce customcert_elements.
 */
function polarita_ensure_certificate(stdClass $course, array $courseData, stdClass $quiz, ?stdClass $offlineQuiz = null): stdClass {
    global $DB;

    $shortname = (string)$courseData['code'];
    $passingPct = (float)$courseData['quiz']['passing_grade_pct'];
    $certTitle = (string)$courseData['certificate_title'];
    $requiresInPerson = !empty($courseData['requires_in_person_exam']) || !empty($courseData['offline_quiz']);

    $quizGradeItemId = (int)$DB->get_field('grade_items', 'id', [
        'courseid' => $course->id,
        'itemtype' => 'mod',
        'itemmodule' => 'quiz',
        'iteminstance' => $quiz->id,
        'itemnumber' => 0,
    ], MUST_EXIST);

    if ($requiresInPerson) {
        if (!$offlineQuiz || empty($offlineQuiz->cmid)) {
            throw new RuntimeException("Kurz {$shortname} vyzaduje prezencni zkousku, ale chybi modul offlinequiz pro podminku dokladu.");
        }
        $offlineGradeItemId = (int)($offlineQuiz->gradeitemid ?? $DB->get_field('grade_items', 'id', [
            'courseid' => $course->id,
            'itemtype' => 'mod',
            'itemmodule' => 'offlinequiz',
            'iteminstance' => $offlineQuiz->id,
            'itemnumber' => 0,
        ], MUST_EXIST));
        $offlinePassingPct = (float)($courseData['offline_quiz']['passing_grade_pct'] ?? $passingPct);

        // Dvoustupnova AND podminka: online test >= 80 % A ZAROVEN prezencni komisionalni zkouska >= 80 % + splneni modulu.
        $condition = [
            'op' => '&',
            'c' => [
                ['type' => 'grade', 'id' => $quizGradeItemId, 'min' => $passingPct],
                ['type' => 'grade', 'id' => $offlineGradeItemId, 'min' => $offlinePassingPct],
                ['type' => 'completion', 'cm' => (int)$offlineQuiz->cmid, 'e' => 1],
            ],
            'showc' => [true, true, true],
        ];
        $certIntroHtml = '<p><strong>Podmínka zpřístupnění informativního potvrzení:</strong> Toto informativní PDF potvrzení o absolvování e-learningu a výsledku přezkoušení (nenahrazuje podepsaný originál osvědčení) se zpřístupní výhradně po splnění obou částí programu — online přípravného testu (&ge; ' . (int)round($passingPct) . ' %) <strong>a zároveň</strong> vyhovující prezenční komisionální zkoušky (&ge; ' . (int)round($offlinePassingPct) . ' % a potvrzení splnění komisí). Podepsaný originál dokladu o odborné způsobilosti se všemi náležitostmi vystavuje a předává zkušební komise / studijní oddělení Polarita s.r.o.</p>';
    } else {
        $condition = [
            'op' => '&',
            'c' => [['type' => 'grade', 'id' => $quizGradeItemId, 'min' => $passingPct]],
            'showc' => [true],
        ];
        $certIntroHtml = '<p><strong>Podmínka zpřístupnění:</strong> Doklad se zpřístupní po dosažení alespoň ' . (int)round($passingPct) . ' % z online testu.</p>';
    }

    $cm = polarita_upsert_module($course, 'customcert', "{$shortname}-CERT", $certTitle, [
        'section' => 3,
        'visible' => 1,
        'introeditor' => ['text' => $certIntroHtml, 'format' => FORMAT_HTML, 'itemid' => 0],
        'showdescription' => 1,
        'availabilityconditionsjson' => json_encode($condition, JSON_THROW_ON_ERROR),
        'emailothers' => '',
        'emailstudents' => 0,
        'emailteachers' => 0,
        'issueautomatically' => 0,
        'verifyany' => 1,
    ]);

    if (json_decode($cm->availability ?? 'null', true) != $condition) {
        throw new RuntimeException("Osvedceni {$shortname}-CERT nema nastavenou pozadovanou podminku dostupnosti.");
    }

    $cert = $DB->get_record('customcert', ['id' => $cm->instance], '*', MUST_EXIST);
    if ((int)($cert->verifyany ?? 0) !== 1) {
        $DB->set_field('customcert', 'verifyany', 1, ['id' => $cert->id]);
        $cert->verifyany = 1;
    }
    $pages = (new page_repository())->list_by_template((int)$cert->templateid);
    $page = reset($pages);
    if (!$page) {
        throw new RuntimeException("Sablona customcert {$shortname}-CERT nema stranku.");
    }

    $factory = element_factory::build_with_defaults();
    $elements = new element_repository($factory);

    $layoutRows = polarita_build_certificate_layout($courseData, $shortname, $certTitle, $requiresInPerson);
    $expectedDataByKey = [];

    foreach ($layoutRows as [$elName, $elType, $elText, $posY, $fontSize]) {
        $baseRecord = (object)[
            'pageid' => $page->id,
            'name' => $elName,
            'element' => $elType,
            'posx' => 20,
            'posy' => $posY,
            'refpoint' => 0,
            'alignment' => 'L',
        ];
        $probeInstance = $factory->create($elType, $baseRecord);

        if ($elType === 'qrcode') {
            $form = (object)['width' => 32, 'height' => 32];
        } elseif ($elType === 'date') {
            $dateItem = defined('CUSTOMCERT_DATE_ISSUE') ? CUSTOMCERT_DATE_ISSUE : -1;
            $dateFormat = 'strftimedatefullshort';
            if (class_exists('\mod_customcert\element_helper')
                    && method_exists('\mod_customcert\element_helper', 'get_date_formats')) {
                $formats = \mod_customcert\element_helper::get_date_formats();
                if (is_array($formats) && $formats) {
                    $keys = array_keys($formats);
                    $dateFormat = isset($formats['strftimedatefullshort'])
                        ? 'strftimedatefullshort'
                        : (string)$keys[0];
                }
            }
            $form = (object)[
                'dateitem' => $dateItem,
                'dateformat' => $dateFormat,
                'font' => 'freesans',
                'fontsize' => $fontSize,
                'colour' => '202020',
                'width' => 170,
            ];
        } elseif ($elType === 'code') {
            $form = (object)[
                'font' => 'freesans',
                'fontsize' => $fontSize,
                'colour' => '202020',
                'width' => 170,
            ];
        } else {
            $form = (object)[
                'text' => $elText,
                'font' => 'freesans',
                'fontsize' => $fontSize,
                'colour' => '202020',
                'width' => 170,
            ];
        }

        $jsonData = (string)persistence_helper::to_json_data($probeInstance, $form);
        if (trim($jsonData) === '') {
            throw new RuntimeException("Sablona {$shortname}-CERT vygenerovala prazdna data pro prvek {$elName} ({$elType}).");
        }

        $record = clone $baseRecord;
        $record->data = $jsonData;
        if (isset($form->font)) {
            $record->font = $form->font;
        }
        if (isset($form->fontsize)) {
            $record->fontsize = $form->fontsize;
        }
        if (isset($form->colour)) {
            $record->colour = $form->colour;
        }
        if (isset($form->width)) {
            $record->width = $form->width;
        }

        // Kriticka oprava 1. behu: elementInstance se vytvari AZ s naplnenym $record->data.
        $elementInstance = $factory->create($elType, $record);
        $elKey = $elType . '::' . $elName;
        $expectedDataByKey[$elKey] = $jsonData;

        $existingEl = $DB->get_record('customcert_elements', [
            'pageid' => $page->id,
            'name' => $elName,
            'element' => $elType,
        ]);

        if ($existingEl) {
            if ((string)($existingEl->data ?? '') !== $jsonData
                    || (int)$existingEl->posx !== 20
                    || (int)$existingEl->posy !== $posY) {
                $existingEl->data = $jsonData;
                $existingEl->posx = 20;
                $existingEl->posy = $posY;
                $DB->update_record('customcert_elements', $existingEl);
            }
            continue;
        }

        $elements->create($elementInstance, element_layout::from_record($record));

        // Okamzita kontrola a dosyceni po 1. vlozeni, aby prvek nikdy nezustal s prazdnym polem data.
        $createdEl = $DB->get_record('customcert_elements', [
            'pageid' => $page->id,
            'name' => $elName,
            'element' => $elType,
        ], '*', MUST_EXIST);
        if ((string)($createdEl->data ?? '') !== $jsonData
                || (int)$createdEl->posx !== 20
                || (int)$createdEl->posy !== $posY) {
            $createdEl->data = $jsonData;
            $createdEl->posx = 20;
            $createdEl->posy = $posY;
            $DB->update_record('customcert_elements', $createdEl);
        }
    }

    // Odstran pripadne zastarale prvky z predchozi verze sablony.
    $allPageElements = $DB->get_records('customcert_elements', ['pageid' => $page->id]);
    foreach ($allPageElements as $elRow) {
        $rowKey = (string)$elRow->element . '::' . (string)$elRow->name;
        if (!isset($expectedDataByKey[$rowKey])) {
            $DB->delete_records('customcert_elements', ['id' => $elRow->id]);
        }
    }

    // Tvrdá post-condition kontrola hned po 1. behu: vsechny ocekavane prvky existuji a maji neprazdna data.
    $finalElements = $DB->get_records('customcert_elements', ['pageid' => $page->id]);
    $finalByKey = [];
    foreach ($finalElements as $elRow) {
        $finalByKey[(string)$elRow->element . '::' . (string)$elRow->name] = (string)($elRow->data ?? '');
    }
    foreach ($expectedDataByKey as $elKey => $expectedJson) {
        if (!array_key_exists($elKey, $finalByKey) || trim($finalByKey[$elKey]) === '' || $finalByKey[$elKey] !== $expectedJson) {
            throw new RuntimeException(
                "Sablona customcert {$shortname}-CERT nema po 1. behu ulozena kompletni data prvku {$elKey}."
            );
        }
    }

    return $cert;
}

/**
 * Vrati kanonicky zdrojovy kod verejneho QR overovaciho endpointu mod/customcert/verify_certificate.php (A8).
 *
 * Pravidla vlny I-2:
 * - U kurzu s komisionalni zkouskou (AKAD-E2A-ELEKTRO, AKAD-E2A-VEDOUCI nebo modul offlinequiz) NIKDY nestaci
 *   samotna znamka v grade_grades bez zaznamu o vyhodnocene prezencni zkousce (offlinequiz_results se status='complete'
 *   nebo schvaleneho zaznamu komisionalniho protokolu).
 * - Datum zkousky u komisionalnich kurzu se NIKDY neprebira z online pripravneho/cvicneho testu (quiz_attempts).
 * - U online kurzu bez komise se vylucuji nehodnocene cvicne testy (q.grade > 0).
 */
function polarita_get_verify_certificate_php_source(): string {
    $source = <<<'VERIFYPHP'
<?php
// Polarita s.r.o. — živé QR ověření potvrzení Moodle (oddělení pravosti vydání od aktuální platnosti,
// povinný záznam prezenční zkoušky / komisionálního protokolu pro E2A/VED, kontrola 3leté expirace
// a živé známky >= 80 % zpětně pro stará i nová PDF, bez citlivých PII).

// @codingStandardsIgnoreLine
if (!defined('POLARITA_VERIFY_LIB_ONLY') || !POLARITA_VERIFY_LIB_ONLY) {
    require_once(__DIR__ . '/../../config.php');
}

use mod_customcert\helper;
use mod_customcert\page_helper;
use mod_customcert\verify_certificate_form;

if (!function_exists('polarita_parse_strict_iso_date')) {
    /**
     * Přísně ověří skutečné kalendářní datum YYYY-MM-DD (odmítá neexistující data jako 2026-02-31 nebo 2026-11-31).
     */
    function polarita_parse_strict_iso_date(string $raw, DateTimeZone $tz): ?DateTimeImmutable {
        $clean = trim($raw);
        if (!preg_match('/^(\d{4})-(\d{2})-(\d{2})$/', $clean, $m)) {
            return null;
        }
        $year = (int)$m[1];
        $month = (int)$m[2];
        $day = (int)$m[3];
        if (!checkdate($month, $day, $year)) {
            return null;
        }
        $dt = DateTimeImmutable::createFromFormat('!Y-m-d', $clean, $tz);
        if (!$dt || $dt->format('Y-m-d') !== $clean) {
            return null;
        }
        return $dt->setTime(9, 0, 0);
    }
}

if (!function_exists('polarita_add_three_years_prague')) {
    function polarita_add_three_years_prague(DateTimeImmutable $anchor): DateTimeImmutable {
        $end = $anchor->modify('+3 years');
        if ($anchor->format('m') !== $end->format('m')) {
            $end = $end->modify('-1 day');
        }
        return $end;
    }
}

if (!function_exists('polarita_load_commission_protocol_record')) {
    /**
     * Načte záznam komisionálního protokolu z konfigurace polarita_akademie BEZ zahození záporných nebo neúplných záznamů.
     *
     * Uzavřený kladný protokol vyžaduje:
     * - neprázdné číslo protokolu a platné datum zkoušky YYYY-MM-DD,
     * - výslovný celkový výrok PROSPĚL (záporný výrok NEPROSPĚL se vždy zachová a blokuje platnost),
     * - písemnou část >= 80 % (a při doloženém počtu otázek >= 10 otázek),
     * - ústní část >= 80 % a explicitní oral_passed === true.
     *
     * @return array<string, mixed>|null
     */
    function polarita_load_commission_protocol_record(stdClass $issue): ?array {
        $keys = [
            'commission_protocol_' . (string)$issue->code,
            'commission_protocol_user_' . (int)$issue->courseid . '_' . (int)$issue->userid,
        ];
        foreach ($keys as $cfgKey) {
            $raw = (string)(get_config('polarita_akademie', $cfgKey) ?: '');
            if ($raw === '') {
                continue;
            }
            $decoded = json_decode($raw, true);
            if (!is_array($decoded)) {
                return [
                    'found' => true,
                    'complete' => false,
                    'passed' => false,
                    'is_negative' => false,
                    'protocol_no' => '',
                    'exam_date' => '',
                    'first_issue_date' => '',
                    'reprint_date' => '',
                    'written_pct' => null,
                    'written_total' => null,
                    'oral_pct' => null,
                    'oral_passed' => null,
                    'verdict' => '',
                    'errors' => ['Záznam komisionálního protokolu má neplatný formát JSON.'],
                ];
            }

            $protocolNo = trim((string)($decoded['cislo_protokolu'] ?? $decoded['protocol_no'] ?? ''));
            $examDateStr = trim((string)($decoded['provedeno'] ?? $decoded['exam_date'] ?? ''));
            $firstIssueStr = trim((string)($decoded['datum_prvniho_vydani'] ?? $decoded['datum_vydani'] ?? ''));
            $reprintStr = trim((string)($decoded['datum_dotisku'] ?? ''));
            $isReprintFlag = !empty($decoded['je_dotisk']);
            $tz = new DateTimeZone('Europe/Prague');

            $verdictRaw = trim((string)($decoded['celkovy_vyrok'] ?? $decoded['verdict'] ?? ''));
            $verdictNorm = mb_strtoupper($verdictRaw, 'UTF-8');
            $verdictPass = in_array($verdictNorm, ['PROSPĚL', 'PROSPEL', 'PASS', 'PASSED'], true);
            $verdictFail = in_array($verdictNorm, ['NEPROSPĚL', 'NEPROSPEL', 'FAIL', 'FAILED', 'NEVYHOVĚL', 'NEVYHOVEL'], true);

            // Písemná část: přísná kontrola rozsahů, celkem_otazek >= 10, 0 <= spravne <= celkem, 0 <= body <= max,
            // 0 <= skore_pct <= 100 a bezrozpornosti mezi otázkami, body a procenty (a min. 80 % správných odpovědí i bodů).
            $writtenTotal = null;
            $writtenCountPct = null;
            $writtenPointsPct = null;
            $writtenPct = null;
            $errors = [];
            $isNegative = $verdictFail;
            $isIncomplete = false;

            $hasSpr = array_key_exists('spravne_odpovedi', $decoded) && $decoded['spravne_odpovedi'] !== null && $decoded['spravne_odpovedi'] !== '';
            $hasCel = array_key_exists('celkem_otazek', $decoded) && $decoded['celkem_otazek'] !== null && $decoded['celkem_otazek'] !== '';
            if ($hasSpr && !$hasCel) {
                $errors[] = 'Protokol uvádí spravne_odpovedi bez celkem_otazek.';
                $isNegative = true;
            }
            if ($hasCel) {
                if (!is_numeric($decoded['celkem_otazek']) || (float)$decoded['celkem_otazek'] != (float)(int)$decoded['celkem_otazek']) {
                    $errors[] = 'Pole celkem_otazek musí být celé číslo.';
                    $isNegative = true;
                } else {
                    $writtenTotal = (int)$decoded['celkem_otazek'];
                    if ($writtenTotal < 10) {
                        $errors[] = sprintf('Písemná část komisionální zkoušky musí obsahovat alespoň 10 otázek (zjištěno %d).', $writtenTotal);
                        $isNegative = true;
                    }
                    if ($hasSpr) {
                        if (!is_numeric($decoded['spravne_odpovedi']) || (float)$decoded['spravne_odpovedi'] != (float)(int)$decoded['spravne_odpovedi']) {
                            $errors[] = 'Pole spravne_odpovedi musí být celé číslo.';
                            $isNegative = true;
                        } else {
                            $sprInt = (int)$decoded['spravne_odpovedi'];
                            if ($sprInt < 0 || $sprInt > $writtenTotal) {
                                $errors[] = sprintf('Neplatný počet správných odpovědí (%d/%d — mimo povolený rozsah 0..%d).', $sprInt, $writtenTotal, $writtenTotal);
                                $isNegative = true;
                            } elseif ($writtenTotal > 0) {
                                $writtenCountPct = ((float)$sprInt / (float)$writtenTotal) * 100.0;
                                if ($writtenCountPct + 1e-6 < 80.0) {
                                    $errors[] = sprintf('Podíl správných odpovědí v písemné části (%d/%d = %.2f %%) nesplňuje povinnou hranici 80 %%.', $sprInt, $writtenTotal, $writtenCountPct);
                                    $isNegative = true;
                                }
                            }
                        }
                    }
                }
            }

            $hasBodyDos = array_key_exists('pisemna_body_dosazene', $decoded) && $decoded['pisemna_body_dosazene'] !== null && $decoded['pisemna_body_dosazene'] !== '';
            $hasBodyMax = array_key_exists('pisemna_body_max', $decoded) && $decoded['pisemna_body_max'] !== null && $decoded['pisemna_body_max'] !== '';
            if ($hasBodyDos || $hasBodyMax) {
                if (!$hasBodyDos || !$hasBodyMax || !is_numeric($decoded['pisemna_body_dosazene']) || !is_numeric($decoded['pisemna_body_max'])) {
                    $errors[] = 'Písemné body musí obsahovat obě číselné hodnoty (pisemna_body_dosazene i pisemna_body_max).';
                    $isNegative = true;
                } else {
                    $bDos = (float)$decoded['pisemna_body_dosazene'];
                    $bMax = (float)$decoded['pisemna_body_max'];
                    if (!$hasCel || $writtenTotal === null || $writtenTotal < 10) {
                        $errors[] = 'Při bodovém hodnocení písemné části musí být explicitně doložen počet otázek (celkem_otazek >= 10).';
                        $isNegative = true;
                    }
                    if ($bMax <= 0.0 || $bDos < 0.0 || $bDos > $bMax + 1e-6) {
                        $errors[] = sprintf('Neplatný rozsah písemných bodů (%.2f / %.2f — mimo 0..max).', $bDos, $bMax);
                        $isNegative = true;
                    } else {
                        $writtenPointsPct = ($bDos / $bMax) * 100.0;
                        if ($hasCel && $hasSpr && $writtenTotal !== null && abs($bMax - (float)$writtenTotal) < 1e-6
                                && is_numeric($decoded['spravne_odpovedi']) && abs($bDos - (float)$decoded['spravne_odpovedi']) > 1e-6) {
                            $errors[] = sprintf(
                                'Rozpor mezi počtem správných odpovědí (%d/%d) a body jednobodového archu (%.2f/%.2f).',
                                (int)$decoded['spravne_odpovedi'],
                                $writtenTotal,
                                $bDos,
                                $bMax
                            );
                            $isNegative = true;
                        }
                        if ($writtenPointsPct + 1e-6 < 80.0) {
                            $errors[] = sprintf('Bodový výsledek písemné části (%.2f/%.2f = %.2f %%) nesplňuje povinnou hranici 80 %%.', $bDos, $bMax, $writtenPointsPct);
                            $isNegative = true;
                        }
                    }
                }
            }

            if ($writtenPointsPct !== null) {
                $writtenPct = $writtenPointsPct;
            } elseif ($writtenCountPct !== null) {
                $writtenPct = $writtenCountPct;
            }

            if (array_key_exists('skore_pct', $decoded) && $decoded['skore_pct'] !== null && $decoded['skore_pct'] !== '') {
                if (!is_numeric($decoded['skore_pct'])) {
                    $errors[] = 'Pole skore_pct v protokolu musí být číslo.';
                    $isNegative = true;
                } else {
                    $manualWritten = (float)$decoded['skore_pct'];
                    if ($manualWritten < 0.0 || $manualWritten > 100.0) {
                        $errors[] = sprintf('Písemné skore_pct (%.2f %%) je mimo platný rozsah 0 až 100 %%.', $manualWritten);
                        $isNegative = true;
                    }
                    if ($writtenPointsPct !== null && abs($manualWritten - $writtenPointsPct) > 0.05) {
                        $errors[] = sprintf('Rozporné písemné skóre v protokolu (%.2f %% vs. %.2f %% z bodů).', $manualWritten, $writtenPointsPct);
                        $isNegative = true;
                    } elseif ($writtenPointsPct === null && $writtenCountPct !== null && abs($manualWritten - $writtenCountPct) > 0.05) {
                        $errors[] = sprintf('Rozporné písemné skóre v protokolu (%.2f %% vs. %.2f %% z počtu otázek).', $manualWritten, $writtenCountPct);
                        $isNegative = true;
                    }
                    if ($writtenPct === null) {
                        $writtenPct = $manualWritten;
                    }
                }
            }

            // Ústní část: vyžaduje explicitní oral_passed === true, 0 <= ustni_vyhovujici <= ustni_celkem, 0 <= pct <= 100 a >= 80 %.
            $oralPct = null;
            $hasOralVyh = array_key_exists('ustni_vyhovujici', $decoded) && $decoded['ustni_vyhovujici'] !== null && $decoded['ustni_vyhovujici'] !== '';
            $hasOralCel = array_key_exists('ustni_celkem', $decoded) && $decoded['ustni_celkem'] !== null && $decoded['ustni_celkem'] !== '';
            if ($hasOralVyh || $hasOralCel) {
                if (!$hasOralVyh || !$hasOralCel || !is_numeric($decoded['ustni_vyhovujici']) || !is_numeric($decoded['ustni_celkem'])) {
                    $errors[] = 'Ústní počty musí obsahovat obě celá čísla (ustni_vyhovujici i ustni_celkem).';
                    $isNegative = true;
                } else {
                    $oVyh = (int)$decoded['ustni_vyhovujici'];
                    $oCel = (int)$decoded['ustni_celkem'];
                    if ($oCel <= 0 || $oVyh < 0 || $oVyh > $oCel) {
                        $errors[] = sprintf('Neplatný počet ústních odpovědí (%d/%d — mimo povolený rozsah 0..%d).', $oVyh, $oCel, $oCel);
                        $isNegative = true;
                    } else {
                        $oralPct = ((float)$oVyh / (float)$oCel) * 100.0;
                    }
                }
            }
            if (array_key_exists('ustni_skore_pct', $decoded) && $decoded['ustni_skore_pct'] !== null && $decoded['ustni_skore_pct'] !== '') {
                if (!is_numeric($decoded['ustni_skore_pct'])) {
                    $errors[] = 'Pole ustni_skore_pct v protokolu musí být číslo.';
                    $isNegative = true;
                } else {
                    $manualOral = (float)$decoded['ustni_skore_pct'];
                    if ($manualOral < 0.0 || $manualOral > 100.0) {
                        $errors[] = sprintf('Ústní skóre ustni_skore_pct (%.2f %%) je mimo platný rozsah 0 až 100 %%.', $manualOral);
                        $isNegative = true;
                    }
                    if ($oralPct !== null && abs($manualOral - $oralPct) > 0.05) {
                        $errors[] = sprintf('Rozporné ústní skóre v protokolu (%.2f %% vs. %.2f %%).', $manualOral, $oralPct);
                        $isNegative = true;
                    }
                    if ($oralPct === null) {
                        $oralPct = $manualOral;
                    }
                }
            }

            $oralPassed = null;
            if (array_key_exists('oral_passed', $decoded) && $decoded['oral_passed'] !== null) {
                if (is_bool($decoded['oral_passed'])) {
                    $oralPassed = $decoded['oral_passed'];
                } else {
                    $rawOp = strtolower(trim((string)$decoded['oral_passed']));
                    if (in_array($rawOp, ['1', 'true', 'yes', 'ano'], true)) {
                        $oralPassed = true;
                    } elseif (in_array($rawOp, ['0', 'false', 'no', 'ne'], true)) {
                        $oralPassed = false;
                    }
                }
            }

            if ($protocolNo === '') {
                $errors[] = 'Komisionální protokol postrádá číslo protokolu.';
                $isIncomplete = true;
            }
            if ($examDateStr === '' || polarita_parse_strict_iso_date($examDateStr, $tz) === null) {
                $errors[] = 'Komisionální protokol postrádá platné skutečné kalendářní datum zkoušky (YYYY-MM-DD).';
                $isNegative = $examDateStr !== '' ? true : $isNegative;
                if ($examDateStr === '') {
                    $isIncomplete = true;
                }
            }
            if ($isReprintFlag && ($firstIssueStr === '' || $reprintStr === '')) {
                $errors[] = 'Dotisk protokolu (je_dotisk=true) vyžaduje vyplnění obou platných dat (datum_prvniho_vydani i datum_dotisku).';
                $isNegative = true;
            }
            if ($reprintStr !== '' && $firstIssueStr === '') {
                $errors[] = 'Dotisk protokolu (datum_dotisku) vyžaduje doložené původní datum prvního vydání (datum_prvniho_vydani).';
                $isNegative = true;
            }
            if ($firstIssueStr !== '' && polarita_parse_strict_iso_date($firstIssueStr, $tz) === null) {
                $errors[] = 'Komisionální protokol obsahuje neexistující kalendářní datum prvního vydání (' . $firstIssueStr . ').';
                $isNegative = true;
            }
            if ($reprintStr !== '' && polarita_parse_strict_iso_date($reprintStr, $tz) === null) {
                $errors[] = 'Komisionální protokol obsahuje neexistující kalendářní datum dotisku (' . $reprintStr . ').';
                $isNegative = true;
            }
            if ($verdictFail) {
                $errors[] = 'Komisionální protokol eviduje záporný výrok NEPROSPĚL.';
                $isNegative = true;
            } elseif (!$verdictPass) {
                $errors[] = 'Komisionální protokol neobsahuje platný celkový výrok PROSPĚL.';
                $isIncomplete = true;
            }
            if ($writtenPct === null) {
                $errors[] = 'Komisionální protokol postrádá vyhodnocený výsledek písemné části.';
                $isIncomplete = true;
            } elseif ($writtenPct + 1e-6 < 80.0) {
                $errors[] = sprintf('Písemná část v komisionálním protokolu (%.2f %%) nesplňuje povinnou hranici 80 %%.', $writtenPct);
                $isNegative = true;
            }
            if ($oralPassed === false) {
                $errors[] = 'Ústní část v komisionálním protokolu je označena jako neúspěšná (oral_passed=false).';
                $isNegative = true;
            } elseif ($oralPassed !== true) {
                $errors[] = 'Komisionální protokol postrádá výslovné potvrzení úspěšnosti ústní části (oral_passed=true).';
                $isIncomplete = true;
            }
            if ($oralPct === null) {
                $errors[] = 'Komisionální protokol postrádá číselné hodnocení ústní části (ustni_skore_pct nebo počty).';
                $isIncomplete = true;
            } elseif ($oralPct + 1e-6 < 80.0) {
                $errors[] = sprintf('Ústní část v komisionálním protokolu (%.2f %%) nesplňuje povinnou hranici 80 %%.', $oralPct);
                $isNegative = true;
            }

            return [
                'found' => true,
                'complete' => !$isIncomplete,
                'passed' => empty($errors) && $verdictPass && !$isNegative && !$isIncomplete,
                'is_negative' => $isNegative,
                'is_incomplete' => $isIncomplete,
                'protocol_no' => $protocolNo,
                'exam_date' => $examDateStr,
                'first_issue_date' => $firstIssueStr,
                'reprint_date' => $reprintStr,
                'is_reprint_flag' => $isReprintFlag,
                'written_pct' => $writtenPct,
                'written_total' => $writtenTotal,
                'oral_pct' => $oralPct,
                'oral_passed' => $oralPassed,
                'verdict' => $verdictNorm,
                'errors' => $errors,
            ];
        }
        return null;
    }
}

if (!function_exists('polarita_evaluate_customcert_issue')) {
    /**
     * Vyhodnotí pravost vydání, aktuální živou známku v Moodle (>= 80 %), existenci záznamu prezenční
     * zkoušky / komisionálního protokolu (pro E2A/VED), stav odvolání a 3letou platnost.
     *
     * @return array<string, mixed>
     */
    function polarita_evaluate_customcert_issue(moodle_database $DB, stdClass $issue, ?DateTimeImmutable $nowOverride = null): array {
        $tz = new DateTimeZone('Europe/Prague');
        $now = ($nowOverride ?? new DateTimeImmutable('now', $tz))->setTimezone($tz);
        $todayIso = $now->format('Y-m-d');

        $courseShortname = (string)($issue->courseshortname ?? '');
        $isE2A = in_array($courseShortname, ['AKAD-E2A-ELEKTRO', 'AKAD-E2A-VEDOUCI'], true);
        $hasOfflineExam = $isE2A || $DB->record_exists('offlinequiz', ['course' => (int)$issue->courseid]);

        $revocationReasons = [];
        $missingProtocolOnly = false;
        $explicitRevoked = (string)(get_config('polarita_akademie', 'cert_revoked_' . (string)$issue->code) ?: '');
        if ($explicitRevoked !== '') {
            $revocationReasons[] = 'Potvrzení bylo odvoláno / zneplatněno: ' . $explicitRevoked;
        }

        // 1. Kontrola všech živých podmínek dostupnosti (známky >= 80 % v online testu i prezenční zkoušce).
        $modId = (int)$DB->get_field('modules', 'id', ['name' => 'customcert']);
        $cm = $modId ? $DB->get_record('course_modules', ['module' => $modId, 'instance' => (int)$issue->certificateid]) : false;
        $checkedGradeItemIds = [];

        if ($cm && !empty($cm->availability)) {
            $avail = json_decode((string)$cm->availability, true);
            $conditions = is_array($avail['c'] ?? null) ? $avail['c'] : [];
            foreach ($conditions as $cond) {
                if (!is_array($cond)) {
                    continue;
                }
                if (($cond['type'] ?? '') === 'grade' && !empty($cond['id'])) {
                    $giId = (int)$cond['id'];
                    $minPct = isset($cond['min']) ? (float)$cond['min'] : 80.0;
                    $checkedGradeItemIds[$giId] = true;
                    $gi = $DB->get_record('grade_items', ['id' => $giId]);
                    if ($gi) {
                        $gg = $DB->get_record('grade_grades', ['itemid' => $giId, 'userid' => (int)$issue->userid]);
                        $gMax = (float)($gi->grademax ?: 100.0);
                        $livePct = ($gg && $gg->finalgrade !== null && $gMax > 0.0)
                            ? (((float)$gg->finalgrade / $gMax) * 100.0)
                            : null;
                        if ($livePct === null) {
                            $revocationReasons[] = 'Aktuální hodnocení v modulu „' . (string)$gi->itemname . '“ chybí nebo bylo odebráno.';
                        } elseif ($livePct + 1e-6 < $minPct) {
                            $revocationReasons[] = sprintf(
                                'Aktuální živá známka v modulu „%s“ (%.2f %%) je pod povinnou hranicí %.0f %%.',
                                (string)$gi->itemname,
                                $livePct,
                                $minPct
                            );
                        }
                    }
                }
            }
        }

        // 2. Pojistná kontrola živých známek offlinequiz / quiz v kurzu i u starších certifikátů bez availability JSON.
        $gradeItems = $DB->get_records_sql(
            "SELECT id, itemmodule, iteminstance, itemname, gradetype, grademax, gradepass
               FROM {grade_items}
              WHERE courseid = :cid
                AND itemtype = 'mod'
                AND itemmodule IN ('offlinequiz', 'quiz')
                AND gradetype = 1
                AND gradepass > 0",
            ['cid' => (int)$issue->courseid]
        );
        foreach ($gradeItems as $gi) {
            if (isset($checkedGradeItemIds[(int)$gi->id])) {
                continue;
            }
            $gg = $DB->get_record('grade_grades', ['itemid' => (int)$gi->id, 'userid' => (int)$issue->userid]);
            $gMax = (float)($gi->grademax ?: 100.0);
            $passPct = ($gMax > 0.0) ? (((float)$gi->gradepass / $gMax) * 100.0) : 80.0;
            $livePct = ($gg && $gg->finalgrade !== null && $gMax > 0.0)
                ? (((float)$gg->finalgrade / $gMax) * 100.0)
                : null;
            if ($livePct === null || $livePct + 1e-6 < $passPct) {
                $revocationReasons[] = sprintf(
                    'Aktuální živá známka v modulu „%s“ (%s) nesplňuje povinnou hranici %.0f %%.',
                    (string)$gi->itemname,
                    $livePct === null ? 'bez známky' : sprintf('%.2f %%', $livePct),
                    $passPct
                );
            }
        }

        // 3. Oddělené určení skutečného data zkoušky (datum_zkousky) od data vydání PDF (datum_vydani)
        //    a povinné doložení uzavřeného komisionálního protokolu (písemná + ústní část + výrok) u E2A/VED kurzů.
        $issueTs = (int)$issue->timecreated;
        $examTs = null;
        $firstIssueDt = null;
        $reprintDt = null;
        $protocolRecord = null;
        $hasEvaluatedOfflineExam = false;
        $examEvidenceSource = 'none';
        $negativeProtocol = false;
        $futureDateError = false;

        if ($hasOfflineExam) {
            $protocolRecord = polarita_load_commission_protocol_record($issue);
            $oqRes = $DB->get_records_sql(
                "SELECT r.id, r.offlinequizid, r.offlinegroupid, r.timefinish, r.sumgrades, og.sumgrades AS maxsumgrades, oq.grade AS oqgrade
                   FROM {offlinequiz_results} r
                   JOIN {offlinequiz} oq ON oq.id = r.offlinequizid
                   LEFT JOIN {offlinequiz_groups} og ON og.id = r.offlinegroupid
                  WHERE oq.course = :cid
                    AND r.userid = :uid
                    AND r.status = 'complete'
                    AND r.preview = 0
                    AND r.timefinish > 0
                  ORDER BY r.timefinish DESC",
                ['cid' => (int)$issue->courseid, 'uid' => (int)$issue->userid],
                0,
                1
            );
            if ($oqRes) {
                $oqRow = reset($oqRes);
                $hasEvaluatedOfflineExam = true;
                $examEvidenceSource = 'offlinequiz_results_only';
                if (!empty($oqRow->offlinegroupid)) {
                    $qCount = (int)$DB->count_records('offlinequiz_group_questions', [
                        'offlinequizid' => (int)$oqRow->offlinequizid,
                        'offlinegroupid' => (int)$oqRow->offlinegroupid,
                    ]);
                    if ($qCount > 0 && $qCount < 10) {
                        $revocationReasons[] = sprintf(
                            'Písemný zkušební arch obsahuje pouze %d otázek (povinné minimum je 10 otázek).',
                            $qCount
                        );
                    }
                }
                if ($oqRow->sumgrades !== null && (float)$oqRow->maxsumgrades > 0.0) {
                    $oqPct = ((float)$oqRow->sumgrades / (float)$oqRow->maxsumgrades) * 100.0;
                    if ($oqPct + 1e-6 < 80.0) {
                        $revocationReasons[] = sprintf(
                            'Vyhodnocený výsledek prezenčního archu (%.2f %%) nedosahuje povinné hranice 80 %%.',
                            $oqPct
                        );
                    }
                }
            }

            // Tvrdá pojistka A8: pro komisionální kurz (E2A/VED) NIKDY nestačí samotná známka v grade_grades
            // ani samotný písemný arch offlinequiz_results bez uzavřeného komisionálního protokolu (s písemnou i ústní částí).
            // Záporný protokol (NEPROSPĚL / oral_passed=false / < 80 %) se NIKDY nezahazuje!
            if ($protocolRecord === null) {
                $hadOtherRevocations = !empty($revocationReasons);
                $revocationReasons[] = $hasEvaluatedOfflineExam
                    ? 'Je evidován pouze písemný arch bez uzavřeného komisionálního protokolu (chybí uzavření komise a ústní část) — doklad dosud není platný.'
                    : 'Chybí záznam o uzavřeném komisionálním protokolu (písemná i ústní část zkoušky) — samotná známka v přehledu nestačí k platnosti dokladu.';
                if (!$hadOtherRevocations) {
                    $missingProtocolOnly = true;
                }
            } else {
                $examEvidenceSource = $hasEvaluatedOfflineExam ? 'offlinequiz_and_protocol' : 'commission_protocol';
                if (!empty($protocolRecord['exam_date'])) {
                    $protDt = polarita_parse_strict_iso_date((string)$protocolRecord['exam_date'], $tz);
                    if ($protDt !== null) {
                        $examTs = $protDt->getTimestamp();
                    } else {
                        $revocationReasons[] = 'Neplatné kalendářní datum zkoušky v evidovaném komisionálním protokolu.';
                    }
                }
                if (!empty($protocolRecord['first_issue_date'])) {
                    $parsedFirstDt = polarita_parse_strict_iso_date((string)$protocolRecord['first_issue_date'], $tz);
                    if ($parsedFirstDt === null) {
                        $revocationReasons[] = 'Neplatné kalendářní datum prvního vydání v evidovaném komisionálním protokolu.';
                    } else {
                        $firstIssueDt = $parsedFirstDt;
                        if ($examTs !== null && !empty($protocolRecord['exam_date']) && (string)$protocolRecord['first_issue_date'] < (string)$protocolRecord['exam_date']) {
                            $revocationReasons[] = 'Datum prvního vydání v protokolu nesmí předcházet datu zkoušky.';
                        }
                        if ((string)$protocolRecord['first_issue_date'] > $todayIso) {
                            $revocationReasons[] = sprintf(
                                'Datum prvního vydání dokladu (%s) leží v budoucnosti vůči dnešnímu dni (%s).',
                                (string)$protocolRecord['first_issue_date'],
                                $todayIso
                            );
                            $futureDateError = true;
                        }
                    }
                }
                if (!empty($protocolRecord['is_reprint_flag']) && ($firstIssueDt === null || empty($protocolRecord['reprint_date']))) {
                    $revocationReasons[] = 'Dotisk v evidovaném protokolu (je_dotisk=true) vyžaduje platné datum prvního vydání i datum dotisku.';
                }
                if (!empty($protocolRecord['reprint_date'])) {
                    $parsedReprintDt = polarita_parse_strict_iso_date((string)$protocolRecord['reprint_date'], $tz);
                    if ($parsedReprintDt === null) {
                        $revocationReasons[] = 'Neplatné kalendářní datum dotisku v evidovaném komisionálním protokolu.';
                    } elseif ($firstIssueDt === null) {
                        $revocationReasons[] = 'Dotisk v evidovaném protokolu vyžaduje doložení původního data prvního vydání (datum_prvniho_vydani).';
                    } else {
                        $reprintDt = $parsedReprintDt;
                        if ((string)$protocolRecord['reprint_date'] < $firstIssueDt->format('Y-m-d')) {
                            $revocationReasons[] = 'Datum dotisku v protokolu nesmí předcházet datu prvního vydání.';
                        }
                        if ((string)$protocolRecord['reprint_date'] > $todayIso) {
                            $revocationReasons[] = sprintf(
                                'Datum dotisku dokladu (%s) leží v budoucnosti vůči dnešnímu dni (%s).',
                                (string)$protocolRecord['reprint_date'],
                                $todayIso
                            );
                            $futureDateError = true;
                        }
                    }
                }
                if (!$protocolRecord['passed']) {
                    $hadOtherRevocations = !empty($revocationReasons);
                    foreach ((array)$protocolRecord['errors'] as $pErr) {
                        $revocationReasons[] = (string)$pErr;
                    }
                    if (!empty($protocolRecord['is_negative'])) {
                        $negativeProtocol = true;
                        $missingProtocolOnly = false;
                    } elseif (!empty($protocolRecord['is_incomplete']) && !$hadOtherRevocations) {
                        $missingProtocolOnly = true;
                    }
                }
            }
        } else {
            // Pro čistě online kurzy bez prezenční komise se bere výhradně hodnocený test (q.grade > 0), nikdy cvičný test.
            $qaRes = $DB->get_records_sql(
                "SELECT qa.timefinish
                   FROM {quiz_attempts} qa
                   JOIN {quiz} q ON q.id = qa.quiz
                  WHERE q.course = :cid
                    AND q.grade > 0
                    AND qa.userid = :uid
                    AND qa.state = 'finished'
                    AND qa.timefinish > 0
                  ORDER BY qa.sumgrades DESC, qa.timefinish DESC",
                ['cid' => (int)$issue->courseid, 'uid' => (int)$issue->userid],
                0,
                1
            );
            if ($qaRes) {
                $examTs = (int)reset($qaRes)->timefinish;
                $examEvidenceSource = 'quiz_attempts';
            } elseif ($issueTs > 0) {
                $examTs = $issueTs;
                $examEvidenceSource = 'customcert_issue';
            }
        }

        $issueDt = (new DateTimeImmutable('@' . max(0, $issueTs)))->setTimezone($tz);
        $examDt = null;
        $validityAnchorDt = null;
        $validUntilDt = null;
        if ($examTs !== null && $examTs > 0) {
            $effectiveExamTs = (!$hasOfflineExam && $issueTs > 0 && $issueTs < $examTs) ? $issueTs : $examTs;
            $examDt = (new DateTimeImmutable('@' . $effectiveExamTs))->setTimezone($tz);
            // Tříletá platnost se počítá od data prvního vydání (pokud je evidováno v protokolu), jinak od data zkoušky;
            // případný dotisk tříletou platnost NIKDY neposouvá.
            $validityAnchorDt = $firstIssueDt ?? $examDt;
            $validUntilDt = polarita_add_three_years_prague($validityAnchorDt);

            // Dolní mez data zkoušky: zkouška s datem v budoucnosti nemůže být dnes platná!
            if ($examDt->format('Y-m-d') > $todayIso) {
                $hadOtherRevocations = !empty($revocationReasons);
                $revocationReasons[] = sprintf(
                    'Datum zkoušky (%s) leží v budoucnosti vůči dnešnímu dni (%s) — doklad dosud není platný.',
                    $examDt->format('d. m. Y'),
                    $now->format('d. m. Y')
                );
                if (!$hadOtherRevocations) {
                    $futureDateError = true;
                }
            }
        }

        $isRevoked = !empty($revocationReasons);
        $isExpired = ($validUntilDt !== null && $todayIso > $validUntilDt->format('Y-m-d'));

        if ($isRevoked) {
            if ($negativeProtocol) {
                $statusCode = ($protocolRecord !== null && ($protocolRecord['verdict'] ?? '') === 'NEPROSPĚL')
                    ? 'neprospel'
                    : 'zneplatneno_odvolano';
                $statusLabel = ($statusCode === 'neprospel')
                    ? 'NEPLATNÉ — NEPROSPĚL U KOMISE'
                    : 'ZNEPLATNĚNO / ODVOLÁNO';
            } elseif ($futureDateError) {
                $statusCode = 'budouci_datum_zkousky';
                $statusLabel = 'NEPLATNÉ — BUDOUCÍ DATUM ZKOUŠKY';
            } elseif ($missingProtocolOnly) {
                $statusCode = 'chybi_protokol';
                $statusLabel = 'NEPLATNÉ — CHYBÍ UZAVŘENÝ KOMISIONÁLNÍ PROTOKOL';
            } else {
                $statusCode = 'zneplatneno_odvolano';
                $statusLabel = 'ZNEPLATNĚNO / ODVOLÁNO';
            }
            $isValid = false;
            $reason = implode(' ', $revocationReasons);
        } elseif ($isExpired && $validityAnchorDt !== null && $validUntilDt !== null) {
            $statusCode = 'platnost_vyprsela';
            $statusLabel = 'PLATNOST VYPRŠELA';
            $isValid = false;
            $anchorLabel = ($firstIssueDt !== null) ? 'prvního vydání' : 'data zkoušky';
            $reason = sprintf(
                'Tříletá platnost počítaná od %s (%s) uplynula dne %s.',
                $anchorLabel,
                $validityAnchorDt->format('d. m. Y'),
                $validUntilDt->format('d. m. Y')
            );
        } else {
            $statusCode = 'platne';
            $statusLabel = $isE2A ? 'PLATNÉ INFORMATIVNÍ POTVRZENÍ' : 'PLATNÉ POTVRZENÍ';
            $isValid = true;
            $reason = 'Pravost vydání ověřena, uzavřený komisionální protokol / hodnocení v Moodle splňuje požadované hranice a tříletá lhůta je platná.';
        }

        $effectiveFirstIssueDt = $firstIssueDt ?? $issueDt;
        return [
            'issued' => true,
            'valid' => $isValid,
            'revoked' => $isRevoked,
            'expired' => $isExpired,
            'is_e2a' => $isE2A,
            'has_offline_exam_record' => $hasEvaluatedOfflineExam,
            'has_commission_protocol' => ($protocolRecord !== null && !empty($protocolRecord['passed'])),
            'exam_evidence_source' => $examEvidenceSource,
            'status_code' => $statusCode,
            'status_label' => $statusLabel,
            'reason' => $reason,
            'code' => (string)$issue->code,
            'course_shortname' => $courseShortname,
            'course_fullname' => (string)$issue->coursefullname,
            'certificate_name' => (string)$issue->certificatename,
            'datum_zkousky_iso' => $examDt ? $examDt->format('Y-m-d') : null,
            'datum_zkousky_cz' => $examDt ? $examDt->format('d. m. Y') : 'Nedoloženo (chybí uzavřený komisionální protokol)',
            'datum_prvniho_vydani_iso' => $effectiveFirstIssueDt->format('Y-m-d'),
            'datum_prvniho_vydani_cz' => $effectiveFirstIssueDt->format('d. m. Y'),
            'datum_vydani_iso' => $effectiveFirstIssueDt->format('Y-m-d'),
            'datum_vydani_cz' => $effectiveFirstIssueDt->format('d. m. Y'),
            'datum_vydani_pdf_iso' => $issueDt->format('Y-m-d'),
            'datum_vydani_pdf_cz' => $issueDt->format('d. m. Y'),
            'datum_dotisku_iso' => $reprintDt ? $reprintDt->format('Y-m-d') : null,
            'datum_dotisku_cz' => $reprintDt ? $reprintDt->format('d. m. Y') : null,
            'validity_anchor' => ($firstIssueDt !== null) ? 'first_issue_date' : 'exam_date',
            'platnost_do_iso' => $validUntilDt ? $validUntilDt->format('Y-m-d') : null,
            'platnost_do_cz' => $validUntilDt ? $validUntilDt->format('d. m. Y') : 'Nedoloženo',
        ];
    }
}

if (!function_exists('polarita_can_download_customcert')) {
    /**
     * Jednotná brána pro stažení studentského PDF v mod/customcert/view.php (konzistentní s QR ověřením).
     *
     * U komisionálních kurzů (E2A/VED) nesmí student stáhnout PDF potvrzující splnění prezenční zkoušky,
     * dokud není evidován platný uzavřený komisionální protokol (písemná >= 80 %, ústní >= 80 %, oral_passed=true,
     * výrok PROSPĚL, datum zkoušky <= dnes) a aktuální živé známky v Moodle >= 80 %.
     *
     * @return array{allowed: bool, status_code: string, status_label: string, reason: string}
     */
    function polarita_can_download_customcert(
        moodle_database $DB,
        stdClass $course,
        stdClass $customcert,
        int $userid,
        ?DateTimeImmutable $nowOverride = null
    ): array {
        $courseShortname = (string)($course->shortname ?? '');
        $isE2A = in_array($courseShortname, ['AKAD-E2A-ELEKTRO', 'AKAD-E2A-VEDOUCI'], true);
        $hasOfflineExam = $isE2A || $DB->record_exists('offlinequiz', ['course' => (int)$course->id]);
        if (!$hasOfflineExam) {
            return [
                'allowed' => true,
                'status_code' => 'platne',
                'status_label' => 'PLATNÉ POTVRZENÍ',
                'reason' => 'Online kurz bez prezenční komisionální zkoušky.',
            ];
        }

        $existingIssue = $DB->get_record('customcert_issues', [
            'customcertid' => (int)$customcert->id,
            'userid' => $userid,
        ]);
        $probeIssue = (object)[
            'id' => $existingIssue ? (int)$existingIssue->id : 0,
            'code' => $existingIssue ? (string)$existingIssue->code : ('PENDING-' . (int)$course->id . '-' . $userid),
            'userid' => $userid,
            'courseid' => (int)$course->id,
            'courseshortname' => $courseShortname,
            'coursefullname' => (string)($course->fullname ?? $courseShortname),
            'certificateid' => (int)$customcert->id,
            'certificatename' => (string)($customcert->name ?? ''),
            'verifyany' => (int)($customcert->verifyany ?? 1),
            'timecreated' => $existingIssue ? (int)$existingIssue->timecreated : time(),
        ];
        $eval = polarita_evaluate_customcert_issue($DB, $probeIssue, $nowOverride);
        return [
            'allowed' => (bool)$eval['valid'],
            'status_code' => (string)$eval['status_code'],
            'status_label' => (string)$eval['status_label'],
            'reason' => (string)$eval['reason'],
        ];
    }
}

if (defined('POLARITA_VERIFY_LIB_ONLY') && POLARITA_VERIFY_LIB_ONLY) {
    return;
}

$contextid = optional_param('contextid', context_system::instance()->id, PARAM_INT);
$code = optional_param('code', '', PARAM_ALPHANUMEXT);
$qrcode = optional_param('qrcode', false, PARAM_BOOL);

$context = context::instance_by_id($contextid);
$pageurl = new moodle_url('/mod/customcert/verify_certificate.php', ['contextid' => $contextid]);
if ($code) {
    $pageurl->param('code', $code);
}

if ($context->contextlevel != CONTEXT_SYSTEM) {
    $cm = get_coursemodule_from_id('customcert', $context->instanceid, 0, false, MUST_EXIST);
    $course = $DB->get_record('course', ['id' => $cm->course], '*', MUST_EXIST);
    $customcert = $DB->get_record('customcert', ['id' => $cm->instance], '*', MUST_EXIST);

    if (!$customcert->verifyany) {
        require_login($course, false, $cm);
        require_capability('mod/customcert:verifycertificate', $context);
    } else {
        $PAGE->set_cm($cm, $course);
    }

    $title = $customcert->name;
    $checkallofsite = false;
} else {
    $title = $SITE->fullname;
    $checkallofsite = true;
}

page_helper::page_setup($pageurl, $context, $title);
$PAGE->activityheader->set_attrs(['hidecompletion' => true, 'description' => '']);

if ($context->contextlevel == CONTEXT_SYSTEM) {
    $PAGE->navbar->add(get_string('verifycertificate', 'customcert'));
}

if ($checkallofsite) {
    $verifyallcertificates = get_config('customcert', 'verifyallcertificates');
    $canverifyallcertificates = has_capability('mod/customcert:verifyallcertificates', $context);
    if (!$verifyallcertificates && !$canverifyallcertificates) {
        echo $OUTPUT->header();
        echo $OUTPUT->notification(get_string('cannotverifyallcertificates', 'customcert'));
        echo $OUTPUT->footer();
        exit();
    }
}

$form = new verify_certificate_form($pageurl);
$evaluations = [];
$lookupDone = false;

if ($code) {
    $lookupDone = true;
    $userfields = helper::get_all_user_name_fields('u');
    $sql = "SELECT ci.id, ci.code, u.id AS userid, $userfields, co.id AS courseid,
                   co.shortname AS courseshortname, co.fullname AS coursefullname,
                   c.id AS certificateid, c.name AS certificatename, c.verifyany, ci.timecreated
              FROM {customcert} c
              JOIN {customcert_issues} ci ON c.id = ci.customcertid
              JOIN {course} co ON c.course = co.id
              JOIN {user} u ON ci.userid = u.id
             WHERE ci.code = :code";

    if ($checkallofsite) {
        if (!$canverifyallcertificates) {
            $sql .= " AND c.verifyany = 1";
        }
        $params = ['code' => $code];
    } else {
        $sql .= " AND c.id = :customcertid";
        $params = ['code' => $code, 'customcertid' => $customcert->id];
    }

    if ($issues = $DB->get_records_sql($sql, $params)) {
        foreach ($issues as $issue) {
            $evaluations[] = polarita_evaluate_customcert_issue($DB, $issue);
        }
    }
}

echo $OUTPUT->header();
if (!$qrcode) {
    echo $form->display();
}

if ($lookupDone) {
    $esc = static fn(string $s): string => htmlspecialchars($s, ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8');
    if (empty($evaluations)) {
        echo '<div class="alert alert-danger" role="alert">';
        echo '<h4>DOKLAD NENALEZEN / NEBYLO OVĚŘENO</h4>';
        echo '<p>Zadaný ověřovací kód <code>' . $esc($code) . '</code> nebyl v evidenci portálu Elektro Akademie Polarita nalezen.</p>';
        echo '</div>';
    } else {
        foreach ($evaluations as $ev) {
            $alertClass = $ev['valid'] ? 'alert-success' : 'alert-danger';
            echo '<div class="alert ' . $alertClass . ' polarita-qr-verify-card" data-status="' . $esc((string)$ev['status_code']) . '" data-evidence="' . $esc((string)$ev['exam_evidence_source']) . '" role="alert">';
            echo '<h4 style="margin-top:0">' . $esc((string)$ev['status_label']) . '</h4>';
            echo '<p><strong>Pravost vydání:</strong> Vydání potvrzeno portálem Elektro Akademie Polarita (kód <code>' . $esc((string)$ev['code']) . '</code>).</p>';
            echo '<p><strong>Aktuální platnost:</strong> <strong>' . $esc((string)$ev['status_label']) . '</strong> — ' . $esc((string)$ev['reason']) . '</p>';
            echo '<ul>';
            echo '<li><strong>Kurz / program:</strong> ' . $esc((string)$ev['course_fullname']) . ' (<code>' . $esc((string)$ev['course_shortname']) . '</code>)</li>';
            echo '<li><strong>Datum zkoušky:</strong> ' . $esc((string)$ev['datum_zkousky_cz']) . '</li>';
            echo '<li><strong>Datum prvního vydání:</strong> ' . $esc((string)($ev['datum_prvniho_vydani_cz'] ?? $ev['datum_vydani_cz'])) . '</li>';
            if (!empty($ev['datum_dotisku_cz'])) {
                echo '<li><strong>Datum dotisku:</strong> ' . $esc((string)$ev['datum_dotisku_cz']) . ' (platnost beze změny)</li>';
            }
            $validityBasisLabel = (($ev['validity_anchor'] ?? 'exam_date') === 'first_issue_date')
                ? '3 roky od prvního vydání'
                : '3 roky od data zkoušky';
            echo '<li><strong>Platnost do (' . $esc($validityBasisLabel) . '):</strong> ' . $esc((string)$ev['platnost_do_cz']) . '</li>';
            echo '<li><strong>Vydavatel:</strong> Polarita s.r.o. (IČO 14180324)</li>';
            echo '</ul>';
            if (!empty($ev['is_e2a'])) {
                echo '<p><small><strong>Upozornění:</strong> Stažené PDF z portálu Moodle je pouze informativní náhled o absolvování e-learningu a výsledku přezkoušení a <strong>nenahrazuje podepsaný originál osvědčení</strong> o odborné způsobilosti, který vystavuje a předává zkušební komise / studijní oddělení Polarita s.r.o. Veřejné QR ověření z důvodu ochrany osobních údajů nezveřejňuje citlivé osobní údaje (datum/místo narození, bydliště).</small></p>';
            } else {
                echo '<p><small>Veřejné QR ověření z důvodu ochrany osobních údajů nezveřejňuje citlivé osobní údaje (datum/místo narození, bydliště).</small></p>';
            }
            echo '</div>';
        }
    }
}

echo $OUTPUT->footer();
VERIFYPHP;
    return $source . "\n";
}

/**
 * Idempotentne vlozi serverovou branu do mod/customcert/view.php, aby studentske PDF pro komisionalni kurzy
 * neslo zobrazit ani stahnout (vcetne primeho POST downloadown=1) bez uzavreneho kladneho komisionalniho protokolu.
 */
function polarita_ensure_customcert_view_guard(): bool {
    global $CFG;
    $targets = [
        $CFG->dirroot . '/mod/customcert/view.php',
        '/opt/polarita-akademie/current/public/mod/customcert/view.php',
    ];
    $marker = 'POLARITA_COMMISSION_DOWNLOAD_GUARD_V1';
    $guardBlock = <<<'GUARDPHP'
// POLARITA_COMMISSION_DOWNLOAD_GUARD_V1: sjednocení práva ke stažení PDF s uzavřeným komisionálním protokolem a QR ověřením.
$polaritaDownloadGuard = ['allowed' => true, 'status_code' => 'platne', 'status_label' => '', 'reason' => ''];
if (!$canmanage) {
    if (!defined('POLARITA_VERIFY_LIB_ONLY')) {
        define('POLARITA_VERIFY_LIB_ONLY', true);
    }
    $polaritaVerifyLib = __DIR__ . '/verify_certificate.php';
    if (is_file($polaritaVerifyLib)) {
        require_once($polaritaVerifyLib);
        if (function_exists('polarita_can_download_customcert')) {
            $polaritaDownloadGuard = polarita_can_download_customcert($DB, $course, $customcert, (int)$USER->id);
        }
    }
}
if (!$canmanage && empty($polaritaDownloadGuard['allowed'])) {
    if ($downloadown) {
        http_response_code(403);
        echo $OUTPUT->header();
        echo '<div class="alert alert-danger polarita-download-blocked" data-polarita-download-blocked="'
            . s((string)$polaritaDownloadGuard['status_code']) . '" role="alert">';
        echo '<h4>' . s((string)$polaritaDownloadGuard['status_label']) . '</h4>';
        echo '<p>Stažení informativního PDF není povoleno bez uzavřeného vyhovujícího komisionálního protokolu: '
            . s((string)$polaritaDownloadGuard['reason']) . '</p>';
        echo '</div>';
        echo $OUTPUT->footer($course);
        exit();
    }
    $canreceive = false;
    $polaritaGuardNoticeHtml = '<div class="alert alert-warning polarita-download-blocked" data-polarita-download-blocked="'
        . s((string)$polaritaDownloadGuard['status_code']) . '" role="alert">'
        . '<strong>' . s((string)$polaritaDownloadGuard['status_label']) . ':</strong> '
        . s((string)$polaritaDownloadGuard['reason'])
        . '</div>';
} else {
    $polaritaGuardNoticeHtml = '';
}
GUARDPHP;

    $updatedAny = false;
    foreach (array_unique($targets) as $target) {
        if (!is_file($target) || !is_writable($target)) {
            continue;
        }
        $src = (string)@file_get_contents($target);
        if ($src === '' || str_contains($src, $marker)) {
            continue;
        }
        $anchor1 = "if (!\$downloadown && !\$downloadissue) {";
        $anchor2 = "echo \$issuehtml;";
        if (!str_contains($src, $anchor1) || !str_contains($src, $anchor2)) {
            continue;
        }
        $patched = str_replace($anchor1, $guardBlock . "\n\n" . $anchor1, $src);
        $patched = str_replace($anchor2, "echo \$polaritaGuardNoticeHtml;\n    " . $anchor2, $patched);
        if ($patched !== $src && @file_put_contents($target, $patched) !== false) {
            $updatedAny = true;
        }
    }
    return $updatedAny;
}

/**
 * Vrati zdrojovy kod bezpecneho CLI pomocnika pro provozni zapis uzavreneho komisionalniho protokolu do Moodle.
 */
function polarita_get_publish_protocol_php_source(): string {
    $source = <<<'PUBPHP'
<?php
// Polarita s.r.o. — provozní zápis uzavřeného komisionálního protokolu do Moodle (STDIN JSON -> mdl_config_plugins).
define('CLI_SCRIPT', true);
define('POLARITA_VERIFY_LIB_ONLY', true);

$configCandidates = [
    '/opt/polarita-akademie/current/public/config.php',
    __DIR__ . '/../../config.php',
];
$configLoaded = false;
foreach ($configCandidates as $cfgPath) {
    if (is_file($cfgPath)) {
        require_once($cfgPath);
        $configLoaded = true;
        break;
    }
}
if (!$configLoaded) {
    fwrite(STDERR, "Chybi config.php Moodle.\n");
    exit(1);
}
$verifyLib = $CFG->dirroot . '/mod/customcert/verify_certificate.php';
if (is_file($verifyLib)) {
    require_once($verifyLib);
}

$rawStdin = stream_get_contents(STDIN);
$data = json_decode((string)$rawStdin, true);
if (!is_array($data)) {
    fwrite(STDERR, "Vstup na STDIN musi byt platny JSON objekt protokolu.\n");
    exit(1);
}

$resolveOnly = in_array('--resolve-identity', (array)($argv ?? []), true) || !empty($data['resolve_identity_only']);
$restoreMode = in_array('--restore-snapshot', (array)($argv ?? []), true) || !empty($data['restore_snapshot_only']);
if ($restoreMode) {
    $snap = $data['snapshot'] ?? null;
    if (!is_array($snap)) {
        fwrite(STDERR, "Chybi platny objekt snapshot pro obnovu.\n");
        exit(1);
    }
    $restoredKeys = [];
    foreach ($snap as $k => $v) {
        $keyName = trim((string)$k);
        if (!preg_match('/^commission_protocol_(?:history_)?(?:user_\d+_\d+|[A-Za-z0-9_-]+)$/', $keyName)) {
            fwrite(STDERR, "Nepovoleny klic ve snapshotu: {$keyName}\n");
            exit(1);
        }
        if ($v === null) {
            unset_config($keyName, 'polarita_akademie');
        } else {
            set_config($keyName, (string)$v, 'polarita_akademie');
        }
        $restoredKeys[] = $keyName;
    }
    cache_helper::purge_by_definition('core', 'config');
    echo json_encode([
        'status' => 'restored',
        'restored_keys' => $restoredKeys,
    ], JSON_UNESCAPED_UNICODE) . "\n";
    exit(0);
}
$tz = new DateTimeZone('Europe/Prague');
$courseCode = strtoupper(trim((string)($data['course_code'] ?? '')));
if (!in_array($courseCode, ['AKAD-E2A-ELEKTRO', 'AKAD-E2A-VEDOUCI'], true)) {
    fwrite(STDERR, "Nepovoleny kurz pro komisionalni protokol: {$courseCode}\n");
    exit(1);
}

$course = $DB->get_record('course', ['shortname' => $courseCode]);
if (!$course) {
    fwrite(STDERR, "Kurz {$courseCode} nebyl v Moodle nalezen.\n");
    exit(1);
}

// Přísné rozlišení existujícího Moodle uživatele a konzistence všech zadaných identifikátorů i overeni_kod v customcert_issues!
$userRecord = null;
if (!empty($data['moodle_userid']) && is_numeric($data['moodle_userid'])) {
    $u = $DB->get_record('user', ['id' => (int)$data['moodle_userid'], 'deleted' => 0]);
    if (!$u) {
        fwrite(STDERR, "Uzivatel moodle_userid=" . (int)$data['moodle_userid'] . " nebyl v Moodle nalezen.\n");
        exit(1);
    }
    $userRecord = $u;
}
if (!empty($data['moodle_username'])) {
    $u = $DB->get_record('user', ['username' => trim((string)$data['moodle_username']), 'deleted' => 0]);
    if (!$u) {
        fwrite(STDERR, "Uzivatel moodle_username=" . trim((string)$data['moodle_username']) . " nebyl v Moodle nalezen.\n");
        exit(1);
    }
    if ($userRecord !== null && (int)$userRecord->id !== (int)$u->id) {
        fwrite(STDERR, "Rozpor mezi moodle_userid a moodle_username.\n");
        exit(1);
    }
    $userRecord = $u;
}
$requestedEmail = strtolower(trim((string)($data['participant_email'] ?? '')));
if ($requestedEmail !== '') {
    $emUsers = $DB->get_records_sql("SELECT * FROM {user} WHERE deleted = 0 AND LOWER(email) = :em", ['em' => $requestedEmail]);
    if (count($emUsers) > 1) {
        fwrite(STDERR, "Nejednoznacny e-mail {$requestedEmail} v Moodle (nalezeno vice uzivatelu).\n");
        exit(1);
    }
    if (count($emUsers) === 1) {
        $u = reset($emUsers);
        if ($userRecord !== null && (int)$userRecord->id !== (int)$u->id) {
            fwrite(STDERR, "Rozpor mezi zadanym e-mailem a Moodle uzivatelem.\n");
            exit(1);
        }
        $userRecord = $u;
    } else {
        fwrite(STDERR, "Uzivatel s e-mailem {$requestedEmail} nebyl v Moodle nalezen nebo neodpovida Moodle uctu.\n");
        exit(1);
    }
}

$codesToWrite = [];
$explicitCode = trim((string)($data['overeni_kod'] ?? ''));
if ($explicitCode !== '') {
    $ciRow = $DB->get_record_sql(
        "SELECT ci.id, ci.code, ci.userid, c.course AS courseid
           FROM {customcert_issues} ci
           JOIN {customcert} c ON c.id = ci.customcertid
          WHERE ci.code = :code",
        ['code' => $explicitCode]
    );
    if (!$ciRow) {
        fwrite(STDERR, "Zadany overeni_kod '{$explicitCode}' neexistuje v mdl_customcert_issues — publikace odmitnuta.\n");
        exit(1);
    }
    if ((int)$ciRow->courseid !== (int)$course->id) {
        fwrite(STDERR, "Zadany overeni_kod '{$explicitCode}' nepatri ke kurzu {$courseCode}.\n");
        exit(1);
    }
    if ($userRecord !== null && (int)$userRecord->id !== (int)$ciRow->userid) {
        fwrite(STDERR, "Zadany overeni_kod '{$explicitCode}' patri jinemu Moodle uzivateli.\n");
        exit(1);
    }
    if ($userRecord === null) {
        $u = $DB->get_record('user', ['id' => (int)$ciRow->userid, 'deleted' => 0]);
        if (!$u) {
            fwrite(STDERR, "Uzivatel svazany s overeni_kod '{$explicitCode}' neexistuje.\n");
            exit(1);
        }
        $userRecord = $u;
    }
    $codesToWrite[] = (string)$ciRow->code;
}

$requestedUc = trim((string)($data['ucastnik_kod'] ?? ''));
if ($userRecord === null && $requestedUc !== '') {
    $idnUsers = $DB->get_records_sql("SELECT * FROM {user} WHERE deleted = 0 AND LOWER(idnumber) = :idn", ['idn' => strtolower($requestedUc)]);
    if (count($idnUsers) === 1) {
        $userRecord = reset($idnUsers);
    } elseif (count($idnUsers) > 1) {
        fwrite(STDERR, "Nejednoznacny ucastnik_kod/idnumber '{$requestedUc}' v Moodle.\n");
        exit(1);
    }
}

if ($userRecord === null) {
    fwrite(STDERR, "Nepodarilo se jednoznacne urcit existujiciho Moodle studenta — publikace odmitnuta.\n");
    exit(1);
}
$userid = (int)$userRecord->id;
$resolvedEmail = strtolower(trim((string)($userRecord->email ?? '')));
if ($requestedEmail !== '' && $resolvedEmail !== $requestedEmail) {
    fwrite(STDERR, "Rozpor mezi zadanym e-mailem ({$requestedEmail}) a skutecnym e-mailem Moodle uzivatele ({$resolvedEmail}).\n");
    exit(1);
}

// Ověř, že student patří ke kurzu (zápis v kurzu, existující issue, nebo známka/arch v kurzu).
$inCourse = $DB->record_exists_sql(
    "SELECT 1 FROM {user_enrolments} ue JOIN {enrol} e ON e.id = ue.enrolid WHERE e.courseid = :cid AND ue.userid = :uid",
    ['cid' => (int)$course->id, 'uid' => $userid]
) || $DB->record_exists_sql(
    "SELECT 1 FROM {customcert_issues} ci JOIN {customcert} c ON c.id = ci.customcertid WHERE c.course = :cid AND ci.userid = :uid",
    ['cid' => (int)$course->id, 'uid' => $userid]
) || $DB->record_exists_sql(
    "SELECT 1 FROM {grade_grades} gg JOIN {grade_items} gi ON gi.id = gg.itemid WHERE gi.courseid = :cid AND gg.userid = :uid",
    ['cid' => (int)$course->id, 'uid' => $userid]
);
if (!$inCourse) {
    fwrite(STDERR, "Moodle uzivatel ID {$userid} neni zapsan v kurzu {$courseCode} ani v nem nema evidovany vysledek.\n");
    exit(1);
}

$certIssues = $DB->get_records_sql(
    "SELECT ci.code
       FROM {customcert_issues} ci
       JOIN {customcert} c ON c.id = ci.customcertid
      WHERE c.course = :cid AND ci.userid = :uid
   ORDER BY ci.id ASC",
    ['cid' => (int)$course->id, 'uid' => $userid]
);
$certCodes = [];
foreach ($certIssues as $ciRow) {
    if (!empty($ciRow->code)) {
        $certCodes[] = (string)$ciRow->code;
        $codesToWrite[] = (string)$ciRow->code;
    }
}
$certCodes = array_values(array_unique($certCodes));
$codesToWrite = array_values(array_unique($codesToWrite));

// Načti dosavadní záznam a historii pro (courseid, userid) včetně případného dříve uloženého ucastnik_kod
$uKey = 'commission_protocol_user_' . (int)$course->id . '_' . $userid;
$histKey = 'commission_protocol_history_user_' . (int)$course->id . '_' . $userid;
$existingRaw = (string)(get_config('polarita_akademie', $uKey) ?: '');
$existingRec = $existingRaw !== '' ? json_decode($existingRaw, true) : null;
if (!is_array($existingRec)) {
    foreach ($codesToWrite as $codeVal) {
        $cRaw = (string)(get_config('polarita_akademie', 'commission_protocol_' . $codeVal) ?: '');
        if ($cRaw !== '') {
            $cDec = json_decode($cRaw, true);
            if (is_array($cDec)) {
                $existingRec = $cDec;
                break;
            }
        }
    }
}
$histRaw = (string)(get_config('polarita_akademie', $histKey) ?: '');
$history = $histRaw !== '' ? json_decode($histRaw, true) : [];
if (!is_array($history)) {
    $history = [];
}

$knownUcMap = [];
$collectUc = static function ($val) use (&$knownUcMap): void {
    $v = trim((string)$val);
    if ($v !== '') {
        $k = strtolower($v);
        if (!isset($knownUcMap[$k])) {
            $knownUcMap[$k] = $v;
        }
    }
};
if (is_array($existingRec) && !empty($existingRec['ucastnik_kod'])) {
    $collectUc($existingRec['ucastnik_kod']);
}
foreach ($history as $hEntry) {
    if (is_array($hEntry) && !empty($hEntry['ucastnik_kod'])) {
        $collectUc($hEntry['ucastnik_kod']);
    }
}
$userIdnumber = trim((string)($userRecord->idnumber ?? ''));
if ($userIdnumber !== '') {
    $collectUc($userIdnumber);
}
if ($requestedUc !== '') {
    $reqUcLower = strtolower($requestedUc);
    foreach ($knownUcMap as $kLower => $kVal) {
        if ($kLower !== $reqUcLower) {
            fwrite(STDERR, "Rozpor mezi zadanym ucastnik_kod '{$requestedUc}' a drive evidovanym kodem '{$kVal}' pro Moodle uzivatele ID {$userid}.\n");
            exit(1);
        }
    }
}
$knownUcastnikKody = array_values($knownUcMap);
$resolvedUc = $requestedUc !== '' ? $requestedUc : (count($knownUcastnikKody) === 1 ? $knownUcastnikKody[0] : '');

if ($resolveOnly) {
    echo json_encode([
        'status' => 'ok',
        'resolve_only' => true,
        'course_id' => (int)$course->id,
        'course_code' => $courseCode,
        'userid' => $userid,
        'username' => trim((string)($userRecord->username ?? '')),
        'user_email' => $resolvedEmail,
        'idnumber' => $userIdnumber,
        'ucastnik_kod' => $resolvedUc,
        'known_ucastnik_kody' => $knownUcastnikKody,
        'cert_codes' => $certCodes,
    ], JSON_UNESCAPED_UNICODE) . "\n";
    exit(0);
}

$protocolNo = trim((string)($data['cislo_protokolu'] ?? ''));
$examDateStr = trim((string)($data['provedeno'] ?? ''));
$firstIssueStr = trim((string)($data['datum_prvniho_vydani'] ?? $data['datum_vydani'] ?? ''));
$reprintStr = trim((string)($data['datum_dotisku'] ?? ''));
$isReprintFlag = !empty($data['je_dotisk']);
$verdictRaw = trim((string)($data['celkovy_vyrok'] ?? ''));
$verdictNorm = mb_strtoupper($verdictRaw, 'UTF-8');
$examiner = trim((string)($data['overil_komisar'] ?? ''));
$allowSupersede = !empty($data['allow_supersede']);
$supersedeReason = trim((string)($data['supersede_reason'] ?? ''));

if ($protocolNo === '') {
    fwrite(STDERR, "Chybi cislo_protokolu.\n");
    exit(1);
}
if ($examiner === '') {
    fwrite(STDERR, "Chybi povinny hodnotitel komise (overil_komisar) — nelze publikovat protokol.\n");
    exit(1);
}
$examDt = function_exists('polarita_parse_strict_iso_date') ? polarita_parse_strict_iso_date($examDateStr, $tz) : null;
if ($examDt === null) {
    fwrite(STDERR, "Neplatne kalendarni datum provedeno: {$examDateStr}\n");
    exit(1);
}
if (!in_array($verdictNorm, ['PROSPĚL', 'PROSPEL', 'NEPROSPĚL', 'NEPROSPEL'], true)) {
    fwrite(STDERR, "Neplatny celkovy_vyrok: {$verdictRaw}\n");
    exit(1);
}
$verdictCanonical = in_array($verdictNorm, ['PROSPĚL', 'PROSPEL'], true) ? 'PROSPĚL' : 'NEPROSPĚL';

// Nikdy nedopočítávat chybějící oral_passed na true!
if (!array_key_exists('oral_passed', $data) || $data['oral_passed'] === null) {
    fwrite(STDERR, "Chybi explicitni pole oral_passed — nelze jej dopocitat.\n");
    exit(1);
}
$oralPassedVal = null;
if (is_bool($data['oral_passed'])) {
    $oralPassedVal = $data['oral_passed'];
} else {
    $rawOp = strtolower(trim((string)$data['oral_passed']));
    if (in_array($rawOp, ['1', 'true', 'yes', 'ano'], true)) {
        $oralPassedVal = true;
    } elseif (in_array($rawOp, ['0', 'false', 'no', 'ne'], true)) {
        $oralPassedVal = false;
    }
}
if ($oralPassedVal === null) {
    fwrite(STDERR, "Neplatna hodnota oral_passed.\n");
    exit(1);
}
if ($verdictCanonical === 'PROSPĚL' && $oralPassedVal !== true) {
    fwrite(STDERR, "Kladny protokol PROSPEL vyzaduje explicitni oral_passed=true.\n");
    exit(1);
}

if (($isReprintFlag || $reprintStr !== '') && ($firstIssueStr === '' || $reprintStr === '')) {
    fwrite(STDERR, "Dotisk protokolu vyzaduje datum_prvniho_vydani i datum_dotisku.\n");
    exit(1);
}
if ($firstIssueStr !== '' && polarita_parse_strict_iso_date($firstIssueStr, $tz) === null) {
    fwrite(STDERR, "Neplatne kalendarni datum_prvniho_vydani: {$firstIssueStr}\n");
    exit(1);
}
if ($reprintStr !== '' && polarita_parse_strict_iso_date($reprintStr, $tz) === null) {
    fwrite(STDERR, "Neplatne kalendarni datum_dotisku: {$reprintStr}\n");
    exit(1);
}
if ($firstIssueStr !== '' && $firstIssueStr < $examDateStr) {
    fwrite(STDERR, "datum_prvniho_vydani nesmi predchazet datu zkousky.\n");
    exit(1);
}
if ($reprintStr !== '' && $firstIssueStr !== '' && $reprintStr < $firstIssueStr) {
    fwrite(STDERR, "datum_dotisku nesmi predchazet datu prvniho vydani.\n");
    exit(1);
}
if ($allowSupersede && $supersedeReason === '') {
    fwrite(STDERR, "Rizeny opravny/storno prepis (allow_supersede) vyzaduje duvod (supersede_reason).\n");
    exit(1);
}

$computeEffectiveDate = static function (array $rec): string {
    $dates = [];
    foreach (['provedeno', 'exam_date', 'datum_prvniho_vydani', 'datum_vydani', 'datum_dotisku'] as $dk) {
        $v = trim((string)($rec[$dk] ?? ''));
        if (preg_match('/^\d{4}-\d{2}-\d{2}$/', $v)) {
            $dates[] = $v;
        }
    }
    return empty($dates) ? '' : max($dates);
};

$newEffectiveDate = max(array_filter([$examDateStr, $firstIssueStr, $reprintStr]));

// Hloubková kontrola 15denního odstupu i proti historii protokolů v Moodle
if ($verdictCanonical === 'PROSPĚL') {
    $priorEntries = $history;
    if (is_array($existingRec)) {
        $priorEntries[] = $existingRec;
    }
    foreach ($priorEntries as $pe) {
        if (!is_array($pe)) {
            continue;
        }
        $peVerdict = mb_strtoupper(trim((string)($pe['celkovy_vyrok'] ?? $pe['verdict'] ?? '')), 'UTF-8');
        if (!in_array($peVerdict, ['NEPROSPĚL', 'NEPROSPEL', 'FAIL', 'FAILED'], true)) {
            continue;
        }
        $peDateStr = trim((string)($pe['provedeno'] ?? $pe['exam_date'] ?? ''));
        $peDt = polarita_parse_strict_iso_date($peDateStr, $tz);
        if ($peDt !== null) {
            $gapDays = (int)$peDt->diff($examDt)->format('%r%a');
            if ($gapDays >= 0 && $gapDays < 15) {
                fwrite(STDERR, "Poruseni 15denniho odstupu v Moodle: predchozi NEPROSPEL dne {$peDateStr}, novy pokus {$examDateStr} ({$gapDays} dnu < 15).\n");
                exit(1);
            }
        }
    }
}

$nextVersionSeq = 1;
if (is_array($existingRec)) {
    $exExamDate = trim((string)($existingRec['provedeno'] ?? $existingRec['exam_date'] ?? ''));
    $exEffectiveDate = $computeEffectiveDate($existingRec);
    $exVerdict = mb_strtoupper(trim((string)($existingRec['celkovy_vyrok'] ?? $existingRec['verdict'] ?? '')), 'UTF-8');
    $exIsPass = in_array($exVerdict, ['PROSPĚL', 'PROSPEL', 'PASS', 'PASSED'], true);
    $nextVersionSeq = max(1, (int)($existingRec['version_seq'] ?? 1)) + 1;

    if ($exExamDate !== '' && $examDateStr < $exExamDate) {
        fwrite(STDERR, "Zastaraly protokol ({$examDateStr}) nesmi prepsat novejsi evidovany protokol ({$exExamDate}).\n");
        exit(1);
    }
    if ($exExamDate !== '' && $examDateStr === $exExamDate) {
        if ($exEffectiveDate !== '' && $newEffectiveDate < $exEffectiveDate) {
            fwrite(STDERR, "Protokol se starsim datem vydani/dotisku ({$newEffectiveDate}) nesmi prepsat novejsi zaznam ({$exEffectiveDate}).\n");
            exit(1);
        }
        if ($exIsPass && $verdictCanonical !== 'PROSPĚL' && !$allowSupersede) {
            fwrite(STDERR, "Platny protokol PROSPEL ({$exExamDate}) nelze tise prepsat na NEPROSPEL bez rizeneho storno rezimu (allow_supersede + supersede_reason).\n");
            exit(1);
        }
    }
}

$record = [
    'cislo_protokolu' => $protocolNo,
    'provedeno' => $examDateStr,
    'celkovy_vyrok' => $verdictCanonical,
    'skore_pct' => (float)($data['skore_pct'] ?? 0),
    'oral_passed' => $oralPassedVal,
    'overil_komisar' => $examiner,
    'version_seq' => $nextVersionSeq,
    'published_at' => (new DateTimeImmutable('now', $tz))->format(DateTimeInterface::ATOM),
];
if ($firstIssueStr !== '') {
    $record['datum_prvniho_vydani'] = $firstIssueStr;
}
if ($reprintStr !== '') {
    $record['datum_dotisku'] = $reprintStr;
    $record['je_dotisk'] = true;
}
if ($allowSupersede) {
    $record['allow_supersede'] = true;
    $record['supersede_reason'] = $supersedeReason;
}
foreach (['spravne_odpovedi', 'celkem_otazek', 'pisemna_body_dosazene', 'pisemna_body_max', 'ustni_vyhovujici', 'ustni_celkem', 'ustni_skore_pct', 'ucastnik_kod', 'spis'] as $optK) {
    if (array_key_exists($optK, $data) && $data[$optK] !== null && $data[$optK] !== '') {
        $record[$optK] = $data[$optK];
    }
}

// Tvrdá pre-flight validace u PROSPĚL ještě PŘED jakýmkoli zápisem do Moodle!
$encoded = json_encode($record, JSON_UNESCAPED_UNICODE | JSON_THROW_ON_ERROR);
if ($verdictCanonical === 'PROSPĚL' && function_exists('polarita_load_commission_protocol_record')) {
    $tmpKey = 'commission_protocol_PREFLIGHT_' . bin2hex(random_bytes(8));
    set_config($tmpKey, $encoded, 'polarita_akademie');
    $loaded = polarita_load_commission_protocol_record((object)[
        'code' => substr($tmpKey, strlen('commission_protocol_')),
        'courseid' => (int)$course->id,
        'userid' => 0,
    ]);
    unset_config($tmpKey, 'polarita_akademie');
    if (!$loaded || empty($loaded['passed'])) {
        cache_helper::purge_by_definition('core', 'config');
        $errMsg = $loaded ? implode('; ', (array)$loaded['errors']) : 'neplatny protokol';
        fwrite(STDERR, "Kladny protokol PROSPEL neprosel prisnou validaci Moodle: {$errMsg}\n");
        exit(1);
    }
}

$previousSnapshot = [];
$snapVal = static function (string $k): ?string {
    $raw = get_config('polarita_akademie', $k);
    return ($raw === false) ? null : (string)$raw;
};
$previousSnapshot[$uKey] = $snapVal($uKey);
$previousSnapshot[$histKey] = $snapVal($histKey);
foreach ($codesToWrite as $codeVal) {
    $cKey = 'commission_protocol_' . $codeVal;
    $previousSnapshot[$cKey] = $snapVal($cKey);
}

$writtenKeys = [];
set_config($uKey, $encoded, 'polarita_akademie');
$writtenKeys[] = $uKey;
foreach ($codesToWrite as $codeVal) {
    $cKey = 'commission_protocol_' . $codeVal;
    set_config($cKey, $encoded, 'polarita_akademie');
    $writtenKeys[] = $cKey;
}
$history[] = $record;
set_config($histKey, json_encode($history, JSON_UNESCAPED_UNICODE | JSON_THROW_ON_ERROR), 'polarita_akademie');
cache_helper::purge_by_definition('core', 'config');

echo json_encode([
    'status' => 'ok',
    'course_id' => (int)$course->id,
    'course_code' => $courseCode,
    'userid' => $userid,
    'user_email' => strtolower(trim((string)($userRecord->email ?? ''))),
    'protocol_no' => $protocolNo,
    'verdict' => $verdictCanonical,
    'version_seq' => $nextVersionSeq,
    'written_keys' => $writtenKeys,
    'previous_snapshot' => $previousSnapshot,
], JSON_UNESCAPED_UNICODE) . "\n";
PUBPHP;
    return $source . "\n";
}

/**
 * Idempotentne synchronizuje pomocnik /etc/polarita-akademie/polarita-zapis-protokol.php.
 */
function polarita_ensure_publish_protocol_helper(): bool {
    $source = polarita_get_publish_protocol_php_source();
    $target = '/etc/polarita-akademie/polarita-zapis-protokol.php';
    $dir = dirname($target);
    if (!is_dir($dir) || !is_writable($dir)) {
        return false;
    }
    if (file_exists($target) && !is_writable($target)) {
        return false;
    }
    $current = file_exists($target) ? @file_get_contents($target) : false;
    if ($current !== $source) {
        return @file_put_contents($target, $source) !== false;
    }
    return false;
}

/**
 * Idempotentne synchronizuje verify_certificate.php, zapisovac protokolu a download guard ve view.php.
 */
function polarita_ensure_verify_certificate_endpoint(): bool {
    global $CFG;
    $source = polarita_get_verify_certificate_php_source();
    $targets = [
        $CFG->dirroot . '/mod/customcert/verify_certificate.php',
        '/opt/polarita-akademie/current/public/mod/customcert/verify_certificate.php',
        '/etc/polarita-akademie/polarita-verify-certificate.php',
    ];
    $updatedAny = false;
    foreach (array_unique($targets) as $target) {
        $dir = dirname($target);
        if (!is_dir($dir) || !is_writable($dir)) {
            continue;
        }
        if (file_exists($target) && !is_writable($target)) {
            continue;
        }
        $current = file_exists($target) ? @file_get_contents($target) : false;
        if ($current !== $source) {
            if (@file_put_contents($target, $source) !== false) {
                $updatedAny = true;
            }
        }
    }
    if (polarita_ensure_customcert_view_guard()) {
        $updatedAny = true;
    }
    if (polarita_ensure_publish_protocol_helper()) {
        $updatedAny = true;
    }
    return $updatedAny;
}

$admin = get_complete_user_data('username', 'spravce') ?: get_admin();
if (!$admin || !is_siteadmin($admin)) {
    throw new RuntimeException('Chybi ucet spravce Moodle.');
}
\core\session\manager::set_user($admin);

$categoriesByCode = [];
foreach ($payload['question_categories'] as $cat) {
    $categoriesByCode[(string)$cat['code']] = $cat;
}

polarita_configure_site();
polarita_ensure_verify_certificate_endpoint();

$studentRoleId = (int)$DB->get_field('role', 'id', ['shortname' => 'student'], MUST_EXIST);

$catalogGovernance = is_array($payload['catalog_governance'] ?? null) ? $payload['catalog_governance'] : [];
$catalogMetaByCode = polarita_index_catalog_question_meta($categoriesByCode, $catalogGovernance);

$summary = [
    'courses_created_or_updated' => 0,
    'lessons_count' => 0,
    'questions_imported' => 0,
    'questions_updated' => 0,
    'quizzes_ready' => 0,
    'practice_quizzes_ready' => 0,
    'offlinequizzes_ready' => 0,
    'offline_manifests' => [],
    'online_prep_confirmations_ready' => 0,
    'calendar_events_ready' => 0,
    'certs_ready' => 0,
];

foreach ($payload['courses'] as $courseData) {
    $shortname = (string)$courseData['code'];

    $transaction = $DB->start_delegated_transaction();
    $course = polarita_ensure_course($courseData);
    $PAGE = new \moodle_page();
    $GLOBALS['PAGE'] = $PAGE;
    $PAGE->set_course($course);

    $runtimeSelfKey = polarita_resolve_runtime_self_enrol_key($shortname);
    polarita_ensure_enrolments($course, $studentRoleId, $runtimeSelfKey);

    $bankCm = polarita_ensure_qbank($course, "{$shortname}-QBANK", "Banka otázek — {$shortname}");
    $neededCategories = array_values(array_unique(array_merge(
        $courseData['quiz']['categories'] ?? [],
        $courseData['offline_quiz']['categories'] ?? []
    )));

    $qResult = polarita_import_questions($bankCm, $neededCategories, $categoriesByCode);
    $summary['questions_imported'] += $qResult['imported'];
    $summary['questions_updated'] += (int)($qResult['updated'] ?? 0);

    $lessonCms = polarita_ensure_lessons($course, $shortname, $courseData['modules'] ?? []);
    $summary['lessons_count'] += count($lessonCms);

    polarita_ensure_course_guidance($course, $courseData, $lessonCms);

    $practiceQuiz = polarita_ensure_practice_quiz($course, $courseData, $qResult['by_category']);
    if ($practiceQuiz !== null) {
        $summary['practice_quizzes_ready']++;
    }

    $quiz = polarita_ensure_quiz($course, $courseData, $qResult['by_category'], $lessonCms);
    $summary['quizzes_ready']++;

    $transaction->allow_commit();

    $offlineQuiz = null;
    if (!empty($courseData['offline_quiz'])) {
        $offlineTx = $DB->start_delegated_transaction();
        $offlinePassingPct = (float)($courseData['offline_quiz']['passing_grade_pct'] ?? $courseData['passing_grade_pct'] ?? 80.0);
        $examDatesForTerms = !empty($courseData['exam_dates']) && is_array($courseData['exam_dates'])
            ? array_values($courseData['exam_dates'])
            : polarita_default_exam_dates_2027($shortname);
        $termCodes = array_values(array_filter(array_map(
            static fn(array $slot): string => (string)($slot['code'] ?? ''),
            $examDatesForTerms
        )));
        $offlineQuiz = polarita_ensure_offlinequiz($course, $shortname, $courseData['offline_quiz'], $qResult['by_category'], $offlinePassingPct, $catalogGovernance, $termCodes, $catalogMetaByCode);
        $offlineTx->allow_commit();
        $summary['offlinequizzes_ready']++;
        if (!empty($offlineQuiz->sheet_manifest)) {
            $summary['offline_manifests'][$shortname] = $offlineQuiz->sheet_manifest;
        }
    }

    $certTx = $DB->start_delegated_transaction();
    if ($offlineQuiz !== null) {
        polarita_ensure_online_prep_confirmation($course, $courseData, $quiz);
        $summary['online_prep_confirmations_ready']++;
        $summary['calendar_events_ready'] += polarita_ensure_exam_calendar_events($course, $courseData);
    }
    polarita_ensure_certificate($course, $courseData, $quiz, $offlineQuiz);
    $summary['certs_ready']++;
    $certTx->allow_commit();

    rebuild_course_cache((int)$course->id, true);
    $summary['courses_created_or_updated']++;
}

echo json_encode($summary, JSON_UNESCAPED_UNICODE | JSON_PRETTY_PRINT | JSON_THROW_ON_ERROR) . "\n";
