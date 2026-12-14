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
    return [
        [
            'code' => "{$prefix}-2027-01-14",
            'date' => '2027-01-14',
            'start_iso' => '2027-01-14T09:00:00+01:00',
            'duration_minutes' => 180,
            'capacity' => 12,
            'waitlist_enabled' => true,
            'location' => 'Školicí středisko Polarita s.r.o. (pobočka CZ-101)',
        ],
        [
            'code' => "{$prefix}-2027-01-28",
            'date' => '2027-01-28',
            'start_iso' => '2027-01-28T09:00:00+01:00',
            'duration_minutes' => 180,
            'capacity' => 12,
            'waitlist_enabled' => true,
            'location' => 'Školicí středisko Polarita s.r.o. (pobočka CZ-101)',
        ],
        [
            'code' => "{$prefix}-2027-02-11",
            'date' => '2027-02-11',
            'start_iso' => '2027-02-11T09:00:00+01:00',
            'duration_minutes' => 180,
            'capacity' => 12,
            'waitlist_enabled' => true,
            'location' => 'Školicí středisko Polarita s.r.o. (pobočka CZ-101)',
        ],
        [
            'code' => "{$prefix}-2027-02-25",
            'date' => '2027-02-25',
            'start_iso' => '2027-02-25T09:00:00+01:00',
            'duration_minutes' => 180,
            'capacity' => 12,
            'waitlist_enabled' => true,
            'location' => 'Školicí středisko Polarita s.r.o. (pobočka CZ-101)',
        ],
    ];
}

/**
 * Idempotentne publikuje konkretni terminy prezencnich zkousek od ledna 2027 do kurzoveho kalendare Moodle.
 * Vyhledava udalosti podle externiho ID terminu (uuid), pouziva dynamicky cas zacatku a odstranuje zrusene terminy.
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
        $eventUuid = "polarita-exam:{$shortname}:{$termCode}";

        $eventName = "Prezenční komisionální zkouška — {$shortname} ({$dateLabel}, {$timeLabel})";
        $descHtml = '<div class="polarita-kalendar-termin">'
            . '<p><strong>Program:</strong> ' . $esc($courseName) . ' (<code>' . $esc($shortname) . '</code>)</p>'
            . '<p><strong>Termín a čas:</strong> ' . $esc($dateLabel) . ', ' . $esc($timeLabel) . ' (trvání ' . $durationMinutes . ' minut — písemný test arch A/B + ústní přezkoušení před 3člennou komisí Polarita s.r.o., kód termínu <code>' . $esc($termCode) . '</code>).</p>'
            . '<p><strong>Místo konání:</strong> ' . $esc($location) . '</p>'
            . '<p><strong>Kapacita:</strong> ' . $capacity . ' účastníků. Po naplnění kapacity se uplatňuje seznam <strong>náhradníků (waitlist)</strong> — při uvolnění místa nebo vypsání doplňkového termínu vás studijní oddělení neprodleně kontaktuje.</p>'
            . '<p><strong>Rezervace a potvrzení účasti:</strong> Po složení online testu (&ge; 80 %) potvrďte zvolený termín studijnímu oddělení na <a href="tel:+420217217314">+420 217 217 314</a> nebo <a href="mailto:info@polarita.cz">info@polarita.cz</a> (uveďte číslo objednávky a kód termínu <code>' . $esc($termCode) . '</code>).</p>'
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

        // Primarni parovani podle externiho ID terminu (uuid), zalozni migrace starsich udalosti bez uuid.
        $existing = $DB->get_record('event', [
            'courseid' => (int)$course->id,
            'eventtype' => 'course',
            'modulename' => '',
            'uuid' => $eventUuid,
        ]);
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
        "courseid = :courseid AND eventtype = 'course' AND modulename = '' AND (uuid LIKE :prefix OR description LIKE :marker)",
        [
            'courseid' => (int)$course->id,
            'prefix' => "polarita-exam:{$shortname}:%",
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
    <li>V sekci <em>Osvědčení</em> se po zaznamenání vyhovujícího výsledku prezenční komisionální zkoušky (min. {$passingInt} % a splnění prezenčního modulu) odemkne stažení PDF <strong>„{$certTitle}“</strong> — toto PDF slouží výhradně jako <strong>informativní náhled a potvrzení výsledku z e-learningu a nenahrazuje podepsaný originál osvědčení od zkušební komise</strong>. Podepsaný originál dokladu o odborné způsobilosti se všemi náležitostmi vystavuje a předává zkušební komise / studijní oddělení Polarita s.r.o.; tříletá platnost se počítá vždy od <strong>data složení zkoušky</strong> (nikoli od data vydání PDF) a veřejné QR ověření kontroluje aktuální platnost, případnou expiraci i živý výsledek v Moodle.</li>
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
            ['Popisek data vydání', 'text', 'Datum vydání informativního PDF (tříletá platnost se počítá od data zkoušky uvedeného na originálu a QR ověření):', 124, 9],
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
