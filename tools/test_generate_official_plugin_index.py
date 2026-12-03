import json
import io
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import generate_official_plugin_index as generator


class OfficialPluginIndexGeneratorTest(unittest.TestCase):
    OWNER = "SuperMonster003"
    VERSION = "1.0.0"

    def test_transient_server_failure_retries_and_returns_the_complete_resource(self):
        url = "https://raw.githubusercontent.com/owner/repo/tag/strings.xml"
        transient = HTTPError(url, 503, "first byte timeout", {}, None)
        with patch.object(generator, "urlopen", side_effect=[transient, io.BytesIO(b"<resources/>")]) as download, \
                patch.object(generator.time, "sleep") as sleep, redirect_stderr(io.StringIO()):
            self.assertEqual("<resources/>", generator.request_text(url, "text/plain"))
            self.assertEqual(2, download.call_count)
            sleep.assert_called_once_with(1)

    def test_timeout_retries_are_bounded_and_preserve_the_failure(self):
        with patch.object(generator, "urlopen", side_effect=TimeoutError("read timeout")) as download, \
                patch.object(generator.time, "sleep") as sleep, redirect_stderr(io.StringIO()):
            with self.assertRaises(TimeoutError):
                generator.request_text("https://example.test/source", "text/plain")
            self.assertEqual(4, download.call_count)
            self.assertEqual([1, 2, 4], [call.args[0] for call in sleep.call_args_list])

    def test_missing_and_forbidden_sources_are_not_retried(self):
        url = "https://example.test/source"
        for status in (400, 401, 403, 404):
            with self.subTest(status=status), \
                    patch.object(generator, "urlopen", side_effect=HTTPError(url, status, "failed", {}, None)) as download, \
                    patch.object(generator.time, "sleep") as sleep:
                with self.assertRaises(HTTPError):
                    generator.request_text(url, "text/plain")
                self.assertEqual(1, download.call_count)
                sleep.assert_not_called()

    def test_exhausted_retries_cannot_drop_a_declared_published_source(self):
        path = "app/src/main/res/values/strings.xml"
        with patch.object(generator, "urlopen", side_effect=HTTPError("https://example.test", 503, "unavailable", {}, None)) as download, \
                patch.object(generator.time, "sleep"), redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "Cannot read declared published source"):
                generator.fetch_source_text(self.OWNER, "example", "tag", path, {path})
            self.assertEqual(4, download.call_count)

    def test_plugin_center_artwork_precedes_opaque_application_icons(self):
        day = "app/src/main/res/mipmap/ic_plugin_center.png"
        night = "app/src/main/res/mipmap-night/ic_plugin_center.png"
        paths = {day, night, "app/src/main/res/mipmap/ic_launcher_system.png"}
        self.assertEqual(day, generator.resolve_icon_path("@mipmap/ic_launcher_system", paths))
        self.assertEqual(night, generator.resolve_night_icon_path("@mipmap/ic_launcher_system", paths))
        self.assertEqual(day, generator.resolve_icon_path(None, paths))

    def test_legacy_releases_keep_their_existing_icon_paths(self):
        day = "app/src/main/res/mipmap/ic_launcher.png"
        night = "app/src/main/res/mipmap-night/ic_launcher.png"
        self.assertEqual(day, generator.resolve_icon_path("@mipmap/ic_launcher", {day, night}))
        self.assertEqual(night, generator.resolve_night_icon_path("@mipmap/ic_launcher", {day, night}))

    def test_declared_version_download_failure_cannot_downgrade_release_to_zero(self):
        repo = {"name": "AutoJs6-Plugin-Example", "owner": {"login": self.OWNER}}
        release = {"tag_name": "v1.0.0", "published_at": "2026-09-25T00:00:00Z"}
        with patch.object(generator, "api_json", return_value=[release]), \
                patch.object(generator, "fetch_tree_paths", return_value={"version.properties"}), \
                patch.object(generator, "raw_text", return_value=None), \
                patch.object(generator, "build_entries_from_release") as build:
            with self.assertRaisesRegex(RuntimeError, "declared published source.*version.properties"):
                generator.build_entries(repo)
            build.assert_not_called()

    def test_transient_empty_releases_list_is_retried_before_building_entries(self):
        repo = {"name": "AutoJs6-Plugin-Example", "owner": {"login": self.OWNER}}
        release = {"tag_name": "v1.0.0", "published_at": "2026-09-25T00:00:00Z"}
        with patch.object(generator, "request_text", side_effect=["[]", "[]", json.dumps([release])]) as download, \
                patch.object(generator, "fetch_tree_paths", return_value=set()), \
                patch.object(generator, "build_entries_from_release", return_value=["entry"]) as build, \
                patch.object(generator.time, "sleep") as sleep, redirect_stderr(io.StringIO()):
            self.assertEqual(["entry"], generator.build_entries(repo))
            self.assertEqual(3, download.call_count)
            self.assertEqual([1, 2], [call.args[0] for call in sleep.call_args_list])
            self.assertEqual(release, build.call_args.kwargs["release"])

    def test_persistently_empty_releases_list_still_skips_the_repository(self):
        repo = {"name": "AutoJs6-Plugin-Example", "owner": {"login": self.OWNER}}
        stderr = io.StringIO()
        with patch.object(generator, "api_json", return_value=[]) as request, \
                patch.object(generator, "fetch_tree_paths") as tree, \
                patch.object(generator.time, "sleep") as sleep, redirect_stderr(stderr):
            self.assertEqual([], generator.build_entries(repo))
            self.assertEqual(generator.EMPTY_LIST_ATTEMPTS, request.call_count)
            self.assertEqual(generator.EMPTY_LIST_ATTEMPTS - 1, sleep.call_count)
            self.assertLessEqual(max(call.args[0] for call in sleep.call_args_list), 5)
            tree.assert_not_called()
        self.assertIn("skip AutoJs6-Plugin-Example, latest release unavailable", stderr.getvalue())

    def test_transient_empty_repository_page_is_retried(self):
        repos = [
            {"name": "AutoJs6-Plugin-Zeta"},
            {"name": "AutoJs6-Plugin-Alpha"},
            {"name": "AutoJs6-Plugin-Fork", "fork": True},
            {"name": "Unrelated"},
        ]
        with patch.object(generator, "api_json", side_effect=[[], repos]) as request, \
                patch.object(generator.time, "sleep") as sleep, redirect_stderr(io.StringIO()):
            names = [repo["name"] for repo in generator.fetch_official_repos()]
            self.assertEqual(["AutoJs6-Plugin-Alpha", "AutoJs6-Plugin-Zeta"], names)
            self.assertEqual(2, request.call_count)
            sleep.assert_called_once_with(1)

    def test_error_payload_is_not_retried_as_an_empty_list(self):
        with patch.object(generator, "api_json", return_value={"message": "API error"}) as request, \
                patch.object(generator.time, "sleep") as sleep:
            self.assertEqual({"message": "API error"}, generator.api_json_list("https://example.test/list"))
            self.assertEqual(1, request.call_count)
            sleep.assert_not_called()

    def test_missing_or_truncated_tree_cannot_be_treated_as_absent_metadata(self):
        for response in (None, {}, {"tree": [], "truncated": True}):
            with self.subTest(response=response), patch.object(generator, "safe_api_json", return_value=response):
                with self.assertRaises(RuntimeError):
                    generator.fetch_tree_paths(self.OWNER, "AutoJs6-Plugin-Example", "refs/tags/v1.0.0")
        # A legacy source file absent from a complete tree remains optional.
        with patch.object(generator, "raw_text") as read:
            self.assertIsNone(generator.fetch_source_text(self.OWNER, "example", "tag", "version.properties", set()))
            read.assert_not_called()

    def test_split_nontranslatable_strings_preserve_title_and_localized_description(self):
        files = {
            "app/src/main/res/values/strings.xml": '<resources><string name="plugin_description">Default description</string></resources>',
            "app/src/main/res/values/strings_donottranslate.xml": '<resources><string name="app_name" translatable="false">Three Stove Agent</string></resources>',
            "app/src/main/res/values-en/strings.xml": '<resources><string name="plugin_description">English description</string></resources>',
        }
        with patch.object(generator, "raw_text", side_effect=lambda owner, repo, ref, path: files[path]):
            resources = generator.fetch_string_resources(self.OWNER, "AutoJs6-Plugin-Three-Stove-Agent", "tag", set(files))
        entry = self.build_entries("AutoJs6-Plugin-Three-Stove-Agent", "", self.assets_for("AutoJs6-Plugin-Three-Stove-Agent", [None]), strings_by_dir=resources)[0]
        self.assertEqual("Three Stove Agent", entry["title"])
        self.assertEqual("Default description", entry["localizedDescriptions"]["values"])
        self.assertEqual("English description", entry["localizedDescriptions"]["values-en"])

    def test_plugin_name_res_value_takes_precedence_over_repository_title(self):
        gradle = """
            android {
                defaultConfig {
                    resValue("string", "plugin_name", "AutoJs4 Runtime")
                }
            }
        """
        entry = self.build_entries("AutoJs6-Plugin-AutoJs4-Runtime", gradle, self.assets_for("AutoJs6-Plugin-AutoJs4-Runtime", [None]))[0]
        self.assertEqual("AutoJs4 Runtime", entry["title"])

    def test_split_strings_reject_ambiguous_names_and_unreadable_declared_files(self):
        paths = {"app/src/main/res/values/strings.xml", "app/src/main/res/values/strings_donottranslate.xml"}
        with patch.object(generator, "raw_text", return_value='<resources><string name="app_name">Duplicate</string></resources>'):
            with self.assertRaisesRegex(RuntimeError, "Duplicate string resources"):
                generator.fetch_string_resources(self.OWNER, "example", "tag", paths)
        with patch.object(generator, "raw_text", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "declared published source"):
                generator.fetch_string_resources(self.OWNER, "example", "tag", paths)

    def test_required_repository_coverage_rejects_missing_and_hidden_releases(self):
        item = {"packageName": "example.plugin", "repository": {"owner": self.OWNER, "name": "AutoJs6-Plugin-Example"}, "releases": [{"assets": [{"name": "example.apk"}]}]}
        required = ["AutoJs6-Plugin-Example"]
        generator.validate_repository_coverage([item], required)
        for entries in ([], [{**item, "featured": False}], [{**item, "releases": []}], [item, item]):
            with self.assertRaises(RuntimeError):
                generator.validate_repository_coverage(entries, required)
        for names in ([], required + required, ["../invalid"], "not an array"):
            with self.assertRaises(RuntimeError):
                generator.validate_repository_coverage([item], names)

    def test_latest_published_release_includes_newer_prerelease_and_ignores_drafts(self):
        stable = {"id": 1, "tag_name": "v1.0.0", "published_at": "2026-09-01T00:00:00Z", "prerelease": False}
        candidate = {"id": 2, "tag_name": "v1.1.0-rc.1", "published_at": "2026-09-20T00:00:00Z", "prerelease": True}
        draft = {"id": 3, "tag_name": "v1.1.0", "published_at": "2026-09-21T00:00:00Z", "draft": True}
        unpublished = {"id": 4, "tag_name": "v1.2.0", "published_at": None}
        self.assertIs(candidate, generator.latest_published_release([draft, stable, unpublished, candidate]))
        self.assertTrue(candidate["prerelease"])
        self.assertIsNone(generator.latest_published_release([draft, unpublished]))

    def test_unsuffixed_production_flavor_does_not_publish_test_flavors(self):
        provider = generator.ProductFlavor("provider", "", "", {})
        test = generator.ProductFlavor("nativeTest", ".native_test", "", {})
        asset = {"name": "autojs6-plugin-lua-runtime-v0.1.2-rc.2-arm64-v8a-7B344BB9.apk"}
        groups = generator.group_release_assets_by_flavor("AutoJs6-Plugin-Lua-Runtime", [asset], [provider, test], base_version_name="0.1.2-rc.2")
        self.assertEqual([(provider, [asset]), (test, [])], groups)
        for flavors, assets in (([provider, generator.ProductFlavor("ambiguous", "", "", {})], [asset]), ([provider, test], [{"name": asset["name"].replace("-arm64", "-unknown-arm64") }])):
            with self.assertRaises(RuntimeError):
                generator.group_release_assets_by_flavor("AutoJs6-Plugin-Lua-Runtime", assets, flavors, base_version_name="0.1.2-rc.2")

    def test_latest_published_release_uses_publication_date_and_deterministic_tie_break(self):
        older = {"id": 99, "tag_name": "v1.0.0", "published_at": "2026-09-01T00:00:00Z"}
        newer = {"id": 2, "tag_name": "v1.1.0", "published_at": "2026-09-20T00:00:00Z"}
        tied = {"id": 3, "tag_name": "v1.1.1", "published_at": "2026-09-20T00:00:00Z"}
        self.assertIs(tied, generator.latest_published_release([newer, tied, older]))
        with self.assertRaises(RuntimeError):
            generator.latest_published_release({"message": "API error"})

    def test_latest_published_release_ignores_releases_without_a_version_tag(self):
        plugin = {"id": 1, "tag_name": "v2.1.0", "published_at": "2026-11-04T00:00:00Z"}
        provider = {"id": 2, "tag_name": "v0.3.0-provider-dev", "published_at": "2026-11-05T00:00:00Z", "prerelease": True}
        assets = {"id": 3, "tag_name": "libnode-26.13.0", "published_at": "2026-12-04T00:00:00Z"}
        untagged = {"id": 4, "published_at": "2026-12-05T00:00:00Z"}
        for tag in ("V9.0.0", "9.0.0", "v9", "vnext", "release-v9.0.0"):
            with self.subTest(tag=tag):
                other = {"id": 5, "tag_name": tag, "published_at": "2026-12-06T00:00:00Z"}
                self.assertIs(provider, generator.latest_published_release([plugin, assets, other, provider, untagged]))
        self.assertEqual([provider, plugin], generator.published_releases_newest_first([assets, plugin, untagged, provider]))
        self.assertIsNone(generator.latest_published_release([assets, untagged]))

    def test_multiline_resource_with_trailing_comma_resolves_package_constant(self):
        gradle = '''
            val codeNamespace = "io.github.example.archive"
            defaultConfig {
                applicationId = codeNamespace
                resValue(
                    "string", "plugin_runtime_component",
                    "$codeNamespace/${codeNamespace}.ExplorerActionService",
                )
            }
        '''
        self.assertEqual("io.github.example.archive", generator.parse_application_id_from_build_gradle(gradle))
        values = generator.parse_default_config_res_values(gradle)
        self.assertEqual("io.github.example.archive/io.github.example.archive.ExplorerActionService", values["plugin_runtime_component"])
        with self.assertRaises(RuntimeError):
            generator.parse_default_config_res_values(gradle.replace('val codeNamespace = "io.github.example.archive"', 'val codeNamespace = findPackage()'))

    def test_resource_resolves_an_integer_literal_constant(self):
        gradle = '''
            val requiredHostVersion = 5438
            defaultConfig {
                resValue("string", "plugin_requires_host_version", "$requiredHostVersion")
            }
        '''
        values = generator.parse_default_config_res_values(gradle)
        self.assertEqual("5438", values["plugin_requires_host_version"])
        with self.assertRaises(RuntimeError):
            generator.parse_default_config_res_values(gradle.replace("val requiredHostVersion = 5438", "val requiredHostVersion = base + 1"))

    def test_manifest_host_version_reads_only_explicit_version_properties_loader(self):
        manifest = '<meta-data android:name="requiresHostVersion" android:value="${requiredHostVersion}"/>'
        gradle = '''
            val projectProperties = Properties().apply {
                rootProject.file("version.properties").inputStream().use(::load)
            }
            val requiredHostVersion = projectProperties.getProperty("AUTOJS6_HOST_VERSION_BUILD").toInt()
            manifestPlaceholders["requiredHostVersion"] = requiredHostVersion
        '''
        values = generator.resolve_manifest_placeholders(gradle, manifest, read_source=lambda _: self.fail("unexpected source read"), version_map={"AUTOJS6_HOST_VERSION_BUILD": "5281"})
        self.assertEqual({"requiredHostVersion": "5281"}, values)
        for source, properties in ((gradle, {}), (gradle.replace('"version.properties"', '"local.properties"'), {"AUTOJS6_HOST_VERSION_BUILD": "5281"})):
            with self.assertRaises(RuntimeError):
                generator.resolve_manifest_placeholders(source, manifest, read_source=lambda _: None, version_map=properties)

    def test_android_version_code_offset_preserves_upgrade_identity(self):
        entry = self.build_entries("AutoJs6-Plugin-ImGui", "", self.assets_for("AutoJs6-Plugin-ImGui", [None]), version_map={"VERSION_NAME": "1.0.0", "VERSION_BUILD": "16", "VERSION_CODE_OFFSET": "4"})[0]
        self.assertEqual(20, entry["releases"][0]["versionCode"])
        with self.assertRaises(RuntimeError):
            self.build_entries("AutoJs6-Plugin-ImGui", "", [], version_map={"VERSION_BUILD": "16", "VERSION_CODE_OFFSET": "-1"})

    def test_numeric_resource_reads_version_properties_for_lua_provider(self):
        gradle = '''
            val versionProperties = Properties().apply {
                rootProject.file("version.properties").inputStream().use { stream -> load(stream) }
            }
            defaultConfig {
                resValue("string", "lua_runtime_requires_host_version", versionProperties.getProperty("REQUIRED_HOST_VERSION_CODE"),)
            }
        '''
        properties = {"REQUIRED_HOST_VERSION_CODE": "5281"}
        self.assertEqual({"lua_runtime_requires_host_version": "5281"}, generator.parse_default_config_res_values(gradle, version_map=properties))
        for source, values in ((gradle, {}), (gradle.replace('"version.properties"', '"local.properties"'), properties), (gradle + '\nval versionProperties = unknown()', properties)):
            with self.assertRaises(RuntimeError):
                generator.parse_default_config_res_values(source, version_map=values)

    def test_apk_builder_composite_version_matches_paired_host(self):
        entry = self.build_entries("AutoJs6-Plugin-APK-Builder-Template", "val pluginVersionCode = versions.appVersionCode * 100 + versions.pluginReleaseSeq", self.assets_for("AutoJs6-Plugin-APK-Builder-Template", [None]), version_map={"VERSION_NAME": "1.0.3", "VERSION_BUILD": "45", "HOST_VERSION_NAME": "6.8.0", "HOST_VERSION_BUILD": "5280", "PLUGIN_RELEASE_SEQ": "1"})[0]
        self.assertEqual("1.0.3+autojs6-6.8.0", entry["releases"][0]["versionName"])
        self.assertEqual(528001, entry["releases"][0]["versionCode"])

    PLACEHOLDER_MANIFEST = '<meta-data android:name="requiresHostVersion" android:value="${requiredHost}"/>'
    SOURCE_PLACEHOLDER_GRADLE = r'''
        val contractFile = file("src/main/java/example/Contract.java")
        val requiredHostVersion = Regex("REQUIRED_HOST_VERSION\\s*=\\s*(\\d+)L")
            .find(contractFile.readText())
            ?.groupValues?.get(1)?.toLong()
            ?: throw GradleException("Missing contract")
        defaultConfig {
            manifestPlaceholders["requiredHost"] = requiredHostVersion
        }
    '''

    def test_manifest_placeholder_reads_the_declared_source_constant(self):
        paths = []
        def read(path):
            paths.append(path)
            return "public static final long REQUIRED_HOST_VERSION = 3853L;"
        values = generator.resolve_manifest_placeholders(
            self.SOURCE_PLACEHOLDER_GRADLE, self.PLACEHOLDER_MANIFEST, read_source=read,
        )
        self.assertEqual(["app/src/main/java/example/Contract.java"], paths)
        entries = self.build_entries(
            "AutoJs6-Plugin-Example", self.SOURCE_PLACEHOLDER_GRADLE,
            self.assets_for("AutoJs6-Plugin-Example", [None]),
            manifest_text=self.PLACEHOLDER_MANIFEST, manifest_placeholders=values,
        )
        self.assertEqual(3853, entries[0]["requiresHostVersion"])

    def test_manifest_placeholder_literals_do_not_load_source_files(self):
        for expression in ('"3853"', '3853L', 'requiredHostVersion.toString()'):
            with self.subTest(expression=expression):
                gradle = 'val requiredHostVersion = 3853L\nmanifestPlaceholders["requiredHost"] = ' + expression
                def reject(path):
                    self.fail("Unexpected source read: " + path)
                self.assertEqual({"requiredHost": "3853"}, generator.resolve_manifest_placeholders(
                    gradle, self.PLACEHOLDER_MANIFEST, read_source=reject,
                ))

    def test_manifest_placeholder_rejects_missing_ambiguous_and_escaping_sources(self):
        for source in (None, "", "REQUIRED_HOST_VERSION = 3853L; REQUIRED_HOST_VERSION = 5279L;"):
            with self.subTest(source=source), self.assertRaisesRegex(RuntimeError, "one source constant"):
                generator.resolve_manifest_placeholders(
                    self.SOURCE_PLACEHOLDER_GRADLE, self.PLACEHOLDER_MANIFEST, read_source=lambda path: source,
                )
        gradle = self.SOURCE_PLACEHOLDER_GRADLE.replace("src/main/java/example/Contract.java", "../secret.java")
        with self.assertRaisesRegex(RuntimeError, "Invalid source path"):
            generator.resolve_manifest_placeholders(gradle, self.PLACEHOLDER_MANIFEST, read_source=lambda path: self.fail(path))

    def test_manifest_placeholder_unknown_and_duplicate_assignments_fail_closed(self):
        for gradle in ('', 'manifestPlaceholders["requiredHost"] = unknown()',
                       'manifestPlaceholders["requiredHost"] = 1\nmanifestPlaceholders["requiredHost"] = 2'):
            with self.subTest(gradle=gradle), self.assertRaises(RuntimeError):
                generator.resolve_manifest_placeholders(gradle, self.PLACEHOLDER_MANIFEST, read_source=lambda path: self.fail(path))
        with self.assertRaisesRegex(RuntimeError, "unresolved value"):
            self.build_entries("AutoJs6-Plugin-Example", "", self.assets_for("AutoJs6-Plugin-Example", [None]),
                               manifest_text=self.PLACEHOLDER_MANIFEST)

    def test_manifest_placeholder_keeps_host_version_validation_and_conflict_checks(self):
        for value, gradle, message in (
            ("0", "", "positive decimal integer"),
            ("3853", 'resValue("string", "plugin_requires_host_version", "5279")', "conflicting requiresHostVersion"),
        ):
            with self.subTest(value=value), self.assertRaisesRegex(RuntimeError, message):
                self.build_entries("AutoJs6-Plugin-Example", gradle, self.assets_for("AutoJs6-Plugin-Example", [None]),
                                   manifest_text=self.PLACEHOLDER_MANIFEST, manifest_placeholders={"requiredHost": value})

    def test_schema_version_remains_two_for_additive_optional_fields(self):
        self.assertEqual(2, generator.build_payload([])["schemaVersion"])

    def test_release_metadata_uses_release_tag(self):
        self.assertEqual(
            "refs/tags/v1.0.0",
            generator.release_metadata_ref({"tag_name": "v1.0.0"}, "main"),
        )

    def test_index_owned_admission_path_is_package_and_version_scoped(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "io.github.example.plugin" / "99.json"
            path.parent.mkdir(parents=True)
            path.write_text('{"schemaVersion":1}', encoding="utf-8")

            self.assertEqual(
                '{"schemaVersion":1}',
                generator.read_admission_manifest(
                    root,
                    package_name="io.github.example.plugin",
                    version_code=99,
                ),
            )
            self.assertIsNone(
                generator.read_admission_manifest(
                    root,
                    package_name="../escape",
                    version_code=99,
                )
            )
        self.assertEqual(
            "refs/heads/main",
            generator.release_metadata_ref({}, "main"),
        )

    def test_mobile_asset_match_does_not_accept_mobile_en(self):
        self.assertTrue(
            generator.asset_name_matches_distribution(
                "plugin-v1.0.0-mobile-arm64-v8a-deadbeef.apk",
                "mobile",
            )
        )
        self.assertFalse(
            generator.asset_name_matches_distribution(
                "plugin-v1.0.0-mobile-en-arm64-v8a-deadbeef.apk",
                "mobile",
            )
        )

    def test_v4_flavors_expand_with_exact_mobile_boundary(self):
        repo_name = "AutoJs6-Plugin-Paddle-OCR-PP-OCRv4"
        gradle = self.gradle_with_flavors(
            base_package="io.github.supermonster003.autojs6.plugin.paddleocr.v4",
            plugin_variant="v4",
            flavors=[
                self.flavor(
                    "mobile", ".mobile", "-mobile", "Paddle OCR (PP-OCRv4 Mobile)", "paddle-ocr-pp-ocrv4-mobile"
                ),
                self.flavor(
                    "server", ".server", "-server", "Paddle OCR (PP-OCRv4 Server)", "paddle-ocr-pp-ocrv4-server"
                ),
                self.flavor(
                    "mobileEn",
                    ".mobile.en",
                    "-mobile-en",
                    "Paddle OCR (PP-OCRv4 Mobile EN)",
                    "paddle-ocr-pp-ocrv4-mobile-en",
                ),
            ],
        )
        entries = self.build_entries(repo_name, gradle, self.assets_for(repo_name, ["mobile", "server", "mobile-en"]))
        by_variant = {entry["distributionVariant"]: entry for entry in entries}

        self.assertEqual({"mobile", "server", "mobile-en"}, set(by_variant))
        self.assertEqual(
            "io.github.supermonster003.autojs6.plugin.paddleocr.v4.mobile",
            by_variant["mobile"]["packageName"],
        )
        self.assertEqual(
            "io.github.supermonster003.autojs6.plugin.paddleocr.v4.mobile.en",
            by_variant["mobile-en"]["packageName"],
        )
        self.assertEqual("1.0.0-mobile-en", by_variant["mobile-en"]["releases"][0]["versionName"])
        self.assertEqual("Paddle OCR (PP-OCRv4 Mobile EN)", by_variant["mobile-en"]["title"])
        self.assertEqual("paddle-ocr-pp-ocrv4-mobile-en", by_variant["mobile-en"]["engineId"])
        self.assertTrue(by_variant["mobile"]["featured"])
        self.assertFalse(by_variant["server"]["featured"])
        self.assertFalse(by_variant["mobile-en"]["featured"])
        self.assertAssetVariants(by_variant["mobile"], {"mobile"})
        self.assertAssetVariants(by_variant["mobile-en"], {"mobile-en"})

    def test_v5_mobile_preserves_base_application_id(self):
        repo_name = "AutoJs6-Plugin-Paddle-OCR-PP-OCRv5"
        profiles = [
            "mobile",
            "server",
            "english",
            "korean",
            "latin",
            "eslav",
            "thai",
            "greek",
            "arabic",
            "cyrillic",
            "devanagari",
            "telugu",
            "tamil",
        ]
        gradle = self.gradle_with_flavors(
            base_package="io.github.supermonster003.autojs6.plugin.paddleocr.v5",
            plugin_variant="v5",
            flavors=[
                self.flavor("mobile", "", "-mobile", "Paddle OCR (PP-OCRv5 Mobile)", "paddle-ocr-pp-ocrv5"),
                *[
                    self.flavor(
                        profile,
                        f".{profile}",
                        f"-{profile}",
                        f"Paddle OCR (PP-OCRv5 {profile.title()})",
                        f"paddle-ocr-pp-ocrv5-{profile}",
                    )
                    for profile in profiles
                    if profile != "mobile"
                ],
            ],
        )
        entries = self.build_entries(repo_name, gradle, self.assets_for(repo_name, profiles))
        by_variant = {entry["distributionVariant"]: entry for entry in entries}

        self.assertEqual(13, len(entries))
        self.assertEqual(
            "io.github.supermonster003.autojs6.plugin.paddleocr.v5",
            by_variant["mobile"]["packageName"],
        )
        self.assertEqual("1.0.0-mobile", by_variant["mobile"]["releases"][0]["versionName"])
        self.assertEqual("paddle-ocr-pp-ocrv5", by_variant["mobile"]["engineId"])
        self.assertTrue(by_variant["mobile"]["featured"])
        self.assertTrue(all(not by_variant[profile]["featured"] for profile in profiles if profile != "mobile"))
        self.assertAssetVariants(by_variant["mobile"], {"mobile"})

    def test_v3_only_zh_is_featured_and_zh_hant_uses_its_kebab_token(self):
        repo_name = "AutoJs6-Plugin-Paddle-OCR-PP-OCRv3"
        gradle = self.gradle_with_flavors(
            base_package="io.github.supermonster003.autojs6.plugin.paddleocr.v3",
            plugin_variant="v3",
            flavors=[
                self.flavor("zh", "", "", "Paddle OCR (PP-OCRv3)", "paddle-ocr-pp-ocrv3"),
                self.flavor("en", ".en", "", "Paddle OCR (PP-OCRv3 EN)", "paddle-ocr-pp-ocrv3-en"),
                self.flavor("zhHant", ".zhhant", "", "Paddle OCR (PP-OCRv3 ZH-Hant)", "paddle-ocr-pp-ocrv3-zh-hant"),
            ],
        )
        entries = self.build_entries(repo_name, gradle, self.assets_for(repo_name, ["zh", "en", "zh-hant"]))
        by_variant = {entry["distributionVariant"]: entry for entry in entries}

        self.assertEqual({"zh", "en", "zh-hant"}, set(by_variant))
        self.assertTrue(by_variant["zh"]["featured"])
        self.assertFalse(by_variant["en"]["featured"])
        self.assertFalse(by_variant["zh-hant"]["featured"])
        self.assertEqual(
            "io.github.supermonster003.autojs6.plugin.paddleocr.v3.zhhant",
            by_variant["zh-hant"]["packageName"],
        )
        self.assertAssetVariants(by_variant["zh"], {"zh"})
        self.assertAssetVariants(by_variant["zh-hant"], {"zh-hant"})

    def test_v6_only_small_is_featured(self):
        repo_name = "AutoJs6-Plugin-Paddle-OCR-PP-OCRv6"
        gradle = self.gradle_with_flavors(
            base_package="io.github.supermonster003.autojs6.plugin.paddleocr.v6",
            plugin_variant="v6",
            flavors=[
                self.flavor("tiny", ".tiny", "-tiny", "Paddle OCR (PP-OCRv6 Tiny)", "paddle-ocr-pp-ocrv6-tiny"),
                self.flavor("small", ".small", "-small", "Paddle OCR (PP-OCRv6 Small)", "paddle-ocr-pp-ocrv6-small"),
                self.flavor(
                    "medium", ".medium", "-medium", "Paddle OCR (PP-OCRv6 Medium)", "paddle-ocr-pp-ocrv6-medium"
                ),
            ],
        )
        entries = self.build_entries(repo_name, gradle, self.assets_for(repo_name, ["tiny", "small", "medium"]))
        by_variant = {entry["distributionVariant"]: entry for entry in entries}

        self.assertFalse(by_variant["tiny"]["featured"])
        self.assertTrue(by_variant["small"]["featured"])
        self.assertFalse(by_variant["medium"]["featured"])
        self.assertEqual(
            "io.github.supermonster003.autojs6.plugin.paddleocr.v6.small",
            by_variant["small"]["packageName"],
        )
        self.assertAssetVariants(by_variant["small"], {"small"})
        self.assertAssetVariants(by_variant["tiny"], {"tiny"})

    def test_author_resolves_gradle_resource_before_release_publisher(self):
        repo_name = "AutoJs6-Plugin-Paddle-OCR-PP-OCRv3"
        manifest = '<manifest><application><meta-data android:name="org.autojs.plugin.info.AUTHOR" android:value="@string/plugin_author" /></application></manifest>'
        assets = self.assets_for(repo_name, [None])
        cases = [
            ('defaultConfig { resValue("string", "plugin_author", "TonyJiangWJ") }', {}, manifest, "TonyJiangWJ"),
            ("", {"values": {"plugin_author": "Resource Author"}}, manifest, "Resource Author"),
            ("", {}, manifest.replace("@string/plugin_author", "Literal Author"), "Literal Author"),
            ("", {}, manifest, self.OWNER),
        ]
        for gradle, resources, source, expected in cases:
            with self.subTest(expected=expected):
                entry = self.build_entries(repo_name, gradle, assets, manifest_text=source, strings_by_dir=resources)[0]
                self.assertEqual(expected, entry["author"])

    def test_author_resolves_flavor_resource_override(self):
        repo_name = "AutoJs6-Plugin-Paddle-OCR-PP-OCRv4"
        gradle = self.gradle_with_flavors(
            base_package="io.github.supermonster003.autojs6.plugin.paddleocr.v4",
            plugin_variant="v4",
            flavors=[
                self.flavor("mobile", ".mobile", "-mobile", "Mobile", "mobile-id").replace(
                    'dimension = "ocrProfile"',
                    'dimension = "ocrProfile"\nresValue("string", "plugin_author", "Mobile Author")',
                ),
                self.flavor("server", ".server", "-server", "Server", "server-id"),
            ],
        ).replace('defaultConfig {', 'defaultConfig {\nresValue("string", "plugin_author", "Default Author")')
        manifest = '<meta-data android:name="org.autojs.plugin.info.AUTHOR" android:value="@string/plugin_author" />'
        entries = self.build_entries(repo_name, gradle, self.assets_for(repo_name, ["mobile", "server"]), manifest_text=manifest)
        self.assertEqual({"mobile": "Mobile Author", "server": "Default Author"}, {
            entry["distributionVariant"]: entry["author"] for entry in entries
        })

    def test_single_variant_project_keeps_legacy_shape_and_assets(self):
        repo_name = "AutoJs6-Plugin-Paddle-OCR-PP-OCRv3"
        gradle = """
            val globalApplicationId = "io.github.supermonster003.autojs6.plugin.paddleocr.v3"
            android {
                defaultConfig {
                    applicationId = globalApplicationId
                    resValue("string", "app_name", "Paddle OCR (PP-OCRv3)")
                    resValue("string", "plugin_engine", "paddle-ocr")
                    resValue("string", "plugin_variant", "v3")
                    resValue("string", "plugin_id", "paddle-ocr-pp-ocrv3")
                }
            }
        """
        assets = self.assets_for(repo_name, [None], version="0.2.3")
        entries = self.build_entries(repo_name, gradle, assets, version="0.2.3")

        self.assertEqual(1, len(entries))
        entry = entries[0]
        self.assertEqual("io.github.supermonster003.autojs6.plugin.paddleocr.v3", entry["packageName"])
        self.assertEqual("0.2.3", entry["releases"][0]["versionName"])
        self.assertEqual(assets, entry["releases"][0]["assets"])
        self.assertTrue(entry["featured"])
        self.assertNotIn("distributionVariant", entry)
        self.assertNotIn("requiresHostVersion", entry)

    def test_yolo_routing_and_required_host_version_are_emitted_without_repo_special_case(self):
        repo_name = "AutoJs6-Plugin-Yolo-NCNN"
        gradle = """
            val globalApplicationId = "io.github.supermonster003.autojs6.plugin.yolo.ncnn"
            android {
                defaultConfig {
                    applicationId = globalApplicationId
                    resValue("string", "plugin_engine", "yolo")
                    resValue("string", "plugin_variant", "ncnn")
                    resValue("string", "plugin_id", "yolo-ncnn")
                    resValue("string", "plugin_requires_host_version", "5275")
                }
            }
        """
        manifest = """
            <manifest xmlns:android="http://schemas.android.com/apk/res/android">
                <application>
                    <service android:name=".YoloPluginInfoService">
                        <meta-data
                            android:name="requiresHostVersion"
                            android:value="@string/plugin_requires_host_version" />
                    </service>
                    <service android:name=".provider.YoloProviderService">
                        <meta-data android:value="5275" android:name="requiresHostVersion" />
                    </service>
                </application>
            </manifest>
        """

        entry = self.build_entries(
            repo_name,
            gradle,
            self.assets_for(repo_name, [None]),
            manifest_text=manifest,
        )[0]

        self.assertEqual("yolo", entry["engine"])
        self.assertEqual("ncnn", entry["variant"])
        self.assertEqual("yolo-ncnn", entry["engineId"])
        self.assertEqual(5275, entry["requiresHostVersion"])

    def test_extended_runtime_contract_is_emitted_without_repo_special_case(self):
        package_name = "io.github.example.plugin.detector"
        service_name = f"{package_name}.provider.DetectorService"
        gradle = f'''
            val globalApplicationId = "{package_name}"
            android {{
                defaultConfig {{
                    applicationId = globalApplicationId
                    resValue("string", "plugin_engine", "detector")
                    resValue("string", "plugin_runtime_component", "{package_name}/{service_name}")
                    resValue("string", "plugin_protocol_api_min", "1.0")
                    resValue("string", "plugin_protocol_api_max", "1.2")
                    resValue("string", "plugin_requires_host_version", "5275")
                    resValue("string", "plugin_max_host_version", "5300")
                    resValue("string", "plugin_backend", "ncnn")
                    resValue("string", "plugin_task", "detect")
                    resValue("string", "plugin_decoder", "ultralytics-detect")
                    resValue("string", "plugin_supported_abis", "arm64-v8a")
                }}
            }}
        '''
        manifest = f'''
            <manifest xmlns:android="http://schemas.android.com/apk/res/android">
                <application>
                    <service android:name=".provider.DetectorService">
                        <meta-data android:name="org.autojs.plugin.contract.RUNTIME_COMPONENT"
                            android:value="{package_name}/{service_name}" />
                        <meta-data android:name="org.autojs.plugin.contract.PROTOCOL_API_MIN" android:value="1.0" />
                        <meta-data android:name="org.autojs.plugin.contract.PROTOCOL_API_MAX" android:value="1.2" />
                        <meta-data android:name="org.autojs.plugin.contract.MAX_HOST_VERSION" android:value="5300" />
                        <meta-data android:name="org.autojs.plugin.contract.BACKEND" android:value="ncnn" />
                        <meta-data android:name="org.autojs.plugin.contract.TASK" android:value="detect" />
                        <meta-data android:name="org.autojs.plugin.contract.DECODER" android:value="ultralytics-detect" />
                        <meta-data android:name="org.autojs.plugin.contract.SUPPORTED_ABIS" android:value="arm64-v8a" />
                    </service>
                </application>
            </manifest>
        '''
        asset = self.asset("AutoJs6-Plugin-Detector", None, "arm64-v8a")
        artifact_manifest = self.admission_manifest(
            asset,
            repo_name="AutoJs6-Plugin-Detector",
            package_name=package_name,
            runtime_component=f"{package_name}/{service_name}",
            supported_abis=["arm64-v8a"],
        )

        entry = self.build_entries(
            "AutoJs6-Plugin-Detector",
            gradle,
            [asset],
            manifest_text=manifest,
            admission_manifest_text=artifact_manifest,
        )[0]

        self.assertEqual(f"{package_name}/{service_name}", entry["runtimeComponent"])
        self.assertEqual("1.0", entry["protocolApiMin"])
        self.assertEqual("1.2", entry["protocolApiMax"])
        self.assertEqual(5275, entry["requiresHostVersion"])
        self.assertEqual(5300, entry["maxHostVersion"])
        self.assertEqual("ncnn", entry["backend"])
        self.assertEqual("detect", entry["task"])
        self.assertEqual("ultralytics-detect", entry["decoder"])
        self.assertEqual(["arm64-v8a"], entry["supportedAbis"])
        bound_asset = entry["releases"][0]["assets"][0]
        self.assertEqual("a" * 64, bound_asset["sha256"])
        self.assertEqual(["b" * 64], bound_asset["signerSha256"])
        self.assertEqual(1234, bound_asset["size"])
        self.assertEqual("1.0.0", bound_asset["versionName"])
        self.assertEqual(99, bound_asset["versionCode"])

    def test_legacy_plugin_omits_extended_contract_without_admission_manifest(self):
        entry = self.build_entries(
            "AutoJs6-Plugin-Legacy",
            '''
                android {
                    defaultConfig {
                        applicationId = "io.github.example.plugin.legacy"
                    }
                }
            ''',
            self.assets_for("AutoJs6-Plugin-Legacy", [None]),
        )[0]

        for field in (
            "runtimeComponent",
            "protocolApiMin",
            "protocolApiMax",
            "maxHostVersion",
            "backend",
            "task",
            "decoder",
        ):
            self.assertNotIn(field, entry)
        self.assertNotIn("signerSha256", entry["releases"][0]["assets"][0])

    def test_explicit_malformed_or_incomplete_contract_fails_closed(self):
        package_name = "io.github.example.plugin.invalid"
        service_name = f"{package_name}.ProviderService"
        base_manifest = f'''
            <manifest xmlns:android="http://schemas.android.com/apk/res/android">
                <application><service android:name="{service_name}" /></application>
            </manifest>
        '''
        cases = (
            ("plugin_runtime_component", f"other.package/{service_name}", r"component package"),
            ("plugin_runtime_component", f"{package_name}/{package_name}.MissingService", r"not a declared"),
            ("plugin_protocol_api_min", "1", r"major.minor"),
            ("plugin_protocol_api_min", "1.0", r"declare protocolApiMin and protocolApiMax together"),
            ("plugin_backend", "", r"contract identifier"),
            ("plugin_supported_abis", "arm64-v8a,,x86_64", r"empty entries"),
            ("plugin_supported_abis", "x86_64", r"conflicts with release asset names"),
            ("plugin_max_host_version", "5274", r"lower than requiresHostVersion"),
        )
        for resource, value, message in cases:
            with self.subTest(resource=resource, value=value):
                gradle = f'''
                    android {{
                        defaultConfig {{
                            applicationId = "{package_name}"
                            resValue("string", "plugin_requires_host_version", "5275")
                            resValue("string", "{resource}", "{value}")
                        }}
                    }}
                '''
                with self.assertRaisesRegex(RuntimeError, message):
                    self.build_entries(
                        "AutoJs6-Plugin-Invalid-Contract",
                        gradle,
                        [self.asset("AutoJs6-Plugin-Invalid-Contract", None, "arm64-v8a")],
                        manifest_text=base_manifest,
                    )

    def test_conflicting_contract_sources_fail_closed(self):
        package_name = "io.github.example.plugin.conflict"
        gradle = f'''
            android {{
                defaultConfig {{
                    applicationId = "{package_name}"
                    resValue("string", "plugin_protocol_api_min", "1.0")
                    resValue("string", "plugin_protocol_api_max", "1.0")
                }}
            }}
        '''
        manifest = '''
            <manifest xmlns:android="http://schemas.android.com/apk/res/android">
                <application><service android:name=".ProviderService">
                    <meta-data android:name="org.autojs.plugin.contract.PROTOCOL_API_MIN" android:value="1.1" />
                    <meta-data android:name="org.autojs.plugin.contract.PROTOCOL_API_MAX" android:value="1.1" />
                </service></application>
            </manifest>
        '''
        with self.assertRaisesRegex(RuntimeError, r"conflicting protocolApiMin"):
            self.build_entries(
                "AutoJs6-Plugin-Conflicting-Contract",
                gradle,
                [self.asset("AutoJs6-Plugin-Conflicting-Contract", None, "arm64-v8a")],
                manifest_text=manifest,
            )

    def test_reversed_protocol_range_fails_closed(self):
        gradle = '''
            android {
                defaultConfig {
                    applicationId = "io.github.example.plugin.protocol"
                    resValue("string", "plugin_protocol_api_min", "1.2")
                    resValue("string", "plugin_protocol_api_max", "1.1")
                }
            }
        '''
        with self.assertRaisesRegex(RuntimeError, r"protocolApiMax 1.1 is lower"):
            self.build_entries(
                "AutoJs6-Plugin-Reversed-Protocol",
                gradle,
                [self.asset("AutoJs6-Plugin-Reversed-Protocol", None, "arm64-v8a")],
            )

    def test_admission_manifest_fails_closed_on_unknown_or_drifting_evidence(self):
        package_name = "io.github.example.plugin.artifact"
        gradle = f'''
            android {{ defaultConfig {{ applicationId = "{package_name}" }} }}
        '''
        asset = self.asset("AutoJs6-Plugin-Artifact", None, "arm64-v8a")
        base = json.loads(
            self.admission_manifest(
                asset,
                repo_name="AutoJs6-Plugin-Artifact",
                package_name=package_name,
                supported_abis=["arm64-v8a"],
            )
        )
        mutations = (
            (("artifacts", 0, "sha256"), "short", r"64 hexadecimal"),
            (("artifacts", 0, "sha256"), "d" * 64, r"does not match GitHub release digest"),
            (("artifacts", 0, "sizeBytes"), 4321, r"does not match GitHub release size"),
            (("versionCode",), 100, r"does not match"),
            (("packageName",), "io.github.example.other", r"does not match"),
            (("sourceCommit",), "d" * 40, r"does not match"),
            (("signerSha256",), [], r"non-empty array"),
            (("signerSha256",), ["short"], r"64 hexadecimal"),
            (("unknownField",), True, r"invalid fields"),
        )
        for path, value, message in mutations:
            with self.subTest(path=path):
                document = json.loads(json.dumps(base))
                target = document
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = value
                with self.assertRaisesRegex(RuntimeError, message):
                    self.build_entries(
                        "AutoJs6-Plugin-Artifact",
                        gradle,
                        [asset],
                        admission_manifest_text=json.dumps(document),
                    )

        extra = json.loads(json.dumps(base))
        duplicate = dict(extra["artifacts"][0])
        duplicate["name"] = "unpublished-extra.apk"
        extra["artifacts"].append(duplicate)
        with self.assertRaisesRegex(RuntimeError, r"must match the selected release APK asset names exactly"):
            self.build_entries(
                "AutoJs6-Plugin-Artifact",
                gradle,
                [asset],
                admission_manifest_text=json.dumps(extra),
            )

    def test_manifest_literal_required_host_version_is_supported_without_res_value(self):
        repo_name = "AutoJs6-Plugin-Manifest-Only"
        gradle = """
            android {
                defaultConfig {
                    applicationId = "org.example.manifest.only"
                }
            }
        """
        manifest = """
            <manifest xmlns:android="http://schemas.android.com/apk/res/android">
                <application>
                    <service android:name=".InfoService">
                        <meta-data android:name="requiresHostVersion" android:value="5275" />
                    </service>
                </application>
            </manifest>
        """

        entry = self.build_entries(
            repo_name,
            gradle,
            self.assets_for(repo_name, [None]),
            manifest_text=manifest,
        )[0]

        self.assertEqual(5275, entry["requiresHostVersion"])
        self.assertNotIn("engine", entry)
        self.assertNotIn("variant", entry)
        self.assertNotIn("engineId", entry)

    def test_invalid_required_host_version_fails_closed(self):
        repo_name = "AutoJs6-Plugin-Invalid-Host-Version"
        for value in ("", "0", "-1", "52.74", "latest", str(1 << 63)):
            with self.subTest(value=value):
                gradle = f"""
                    android {{
                        defaultConfig {{
                            applicationId = "org.example.invalid.host.version"
                            resValue("string", "plugin_requires_host_version", "{value}")
                        }}
                    }}
                """
                with self.assertRaisesRegex(RuntimeError, r"positive decimal integer|signed 64-bit"):
                    self.build_entries(repo_name, gradle, self.assets_for(repo_name, [None]))

    def test_unresolved_or_conflicting_manifest_required_host_version_fails_closed(self):
        repo_name = "AutoJs6-Plugin-Conflicting-Host-Version"
        gradle = """
            android {
                defaultConfig {
                    applicationId = "org.example.conflicting.host.version"
                    resValue("string", "plugin_requires_host_version", "5275")
                }
            }
        """
        unresolved = """
            <manifest xmlns:android="http://schemas.android.com/apk/res/android">
                <application><service><meta-data
                    android:name="requiresHostVersion"
                    android:value="@string/missing_host_version" /></service></application>
            </manifest>
        """
        conflicting = unresolved.replace("@string/missing_host_version", "5276")

        with self.assertRaisesRegex(RuntimeError, r"unresolved value"):
            self.build_entries(
                repo_name,
                gradle,
                self.assets_for(repo_name, [None]),
                manifest_text=unresolved,
            )
        with self.assertRaisesRegex(RuntimeError, r"conflicting requiresHostVersion"):
            self.build_entries(
                repo_name,
                gradle,
                self.assets_for(repo_name, [None]),
                manifest_text=conflicting,
            )

    def test_explicit_empty_host_version_resource_is_not_masked_by_strings_fallback(self):
        repo_name = "AutoJs6-Plugin-Resource-Precedence"
        manifest = """
            <manifest xmlns:android="http://schemas.android.com/apk/res/android">
                <application><service><meta-data
                    android:name="requiresHostVersion"
                    android:value="@string/plugin_requires_host_version" /></service></application>
            </manifest>
        """
        strings = {
            "values-en": {
                "plugin_description": "Description",
                "plugin_requires_host_version": "5275",
            }
        }
        explicit_empty_gradle = """
            android {
                defaultConfig {
                    applicationId = "org.example.resource.precedence"
                    resValue("string", "plugin_requires_host_version", "")
                }
            }
        """
        missing_resource_gradle = """
            android {
                defaultConfig {
                    applicationId = "org.example.resource.precedence"
                }
            }
        """

        with self.assertRaisesRegex(RuntimeError, r"positive decimal integer"):
            self.build_entries(
                repo_name,
                explicit_empty_gradle,
                self.assets_for(repo_name, [None]),
                manifest_text=manifest,
                strings_by_dir=strings,
            )

        entry = self.build_entries(
            repo_name,
            missing_resource_gradle,
            self.assets_for(repo_name, [None]),
            manifest_text=manifest,
            strings_by_dir=strings,
        )[0]
        self.assertEqual(5275, entry["requiresHostVersion"])

    def test_blank_or_malformed_routing_value_fails_closed(self):
        repo_name = "AutoJs6-Plugin-Invalid-Routing"
        for resource_key, value in (
            ("plugin_engine", ""),
            ("plugin_variant", "not a route"),
            ("plugin_id", "bad/route"),
        ):
            with self.subTest(resource_key=resource_key, value=value):
                gradle = f"""
                    android {{
                        defaultConfig {{
                            applicationId = "org.example.invalid.routing"
                            resValue("string", "{resource_key}", "{value}")
                        }}
                    }}
                """
                with self.assertRaisesRegex(RuntimeError, r"routing identifier"):
                    self.build_entries(repo_name, gradle, self.assets_for(repo_name, [None]))

    def test_unmatched_multiflavor_asset_fails_generation(self):
        repo_name = "AutoJs6-Plugin-Paddle-OCR-PP-OCRv4"
        gradle = self.gradle_with_flavors(
            base_package="io.github.supermonster003.autojs6.plugin.paddleocr.v4",
            plugin_variant="v4",
            flavors=[
                self.flavor("mobile", ".mobile", "-mobile", "Mobile", "mobile-id"),
                self.flavor("server", ".server", "-server", "Server", "server-id"),
            ],
        )
        assets = self.assets_for(repo_name, ["mobile"])
        assets.append(self.asset(repo_name, "experimental", "arm64-v8a"))

        with self.assertRaisesRegex(RuntimeError, r"failed to assign.*experimental"):
            self.build_entries(repo_name, gradle, assets)

    def test_missing_featured_distribution_asset_fails_generation(self):
        repo_name = "AutoJs6-Plugin-Paddle-OCR-PP-OCRv6"
        gradle = self.gradle_with_flavors(
            base_package="io.github.supermonster003.autojs6.plugin.paddleocr.v6",
            plugin_variant="v6",
            flavors=[
                self.flavor("tiny", ".tiny", "-tiny", "Tiny", "tiny-id"),
                self.flavor("small", ".small", "-small", "Small", "small-id"),
                self.flavor("medium", ".medium", "-medium", "Medium", "medium-id"),
            ],
        )
        assets = self.assets_for(repo_name, ["tiny", "medium"])

        with self.assertRaisesRegex(RuntimeError, r"featured.*without assets=\['small'\]"):
            self.build_entries(repo_name, gradle, assets)

    def build_entries(
        self,
        repo_name,
        gradle,
        assets,
        *,
        version=None,
        manifest_text=None,
        strings_by_dir=None,
        admission_manifest_text=None,
        manifest_placeholders=None,
        version_map=None,
    ):
        version = version or self.VERSION
        if strings_by_dir is None:
            strings_by_dir = {"values-en": {"plugin_description": "Description"}}
        return generator.build_entries_from_release(
            owner=self.OWNER,
            repo_name=repo_name,
            ref=f"refs/tags/v{version}",
            release={
                "tag_name": f"v{version}",
                "name": f"Release {version}",
                "published_at": "2026-07-17T10:00:00Z",
                "html_url": "https://example.test/release",
                "body": "Release notes",
                "author": {"login": self.OWNER},
                "assets": assets,
            },
            tree_paths=set(),
            strings_by_dir=strings_by_dir,
            version_map=version_map or {"VERSION_NAME": version, "VERSION_BUILD": "99"},
            manifest_text=manifest_text or '<manifest><application android:label="@string/app_name" /></manifest>',
            build_gradle=gradle,
            manifest_placeholders=manifest_placeholders,
            admission_manifest_text=admission_manifest_text,
            source_commit="c" * 40,
        )

    def assets_for(self, repo_name, variants, *, version=None):
        return [
            self.asset(repo_name, variant, abi, version=version)
            for variant in variants
            for abi in ("arm64-v8a", "armeabi-v7a", "universal")
        ]

    def asset(self, repo_name, variant, abi, *, version=None):
        stem = f"{repo_name.lower()}-v{version or self.VERSION}"
        if variant:
            stem += f"-{variant}"
        name = f"{stem}-{abi}-0123abcd.apk"
        return {
            "name": name,
            "browser_download_url": f"https://example.test/{name}",
            "size": 1234,
            "digest": "sha256:" + "a" * 64,
        }

    def admission_manifest(
        self,
        asset,
        *,
        repo_name,
        package_name,
        runtime_component=None,
        supported_abis=None,
    ):
        artifact = {
            "name": asset["name"],
            "sha256": "a" * 64,
            "sizeBytes": asset["size"],
        }
        document = {
            "schemaVersion": 1,
            "owner": self.OWNER,
            "repository": repo_name,
            "releaseTag": f"v{self.VERSION}",
            "sourceCommit": "c" * 40,
            "packageName": package_name,
            "versionName": self.VERSION,
            "versionCode": 99,
            "signerSha256": ["b" * 64],
            "artifacts": [artifact],
        }
        if runtime_component is not None:
            document["runtimeComponent"] = runtime_component
        if supported_abis is not None:
            document["supportedAbis"] = supported_abis
        return json.dumps(document)

    @staticmethod
    def flavor(name, application_id_suffix, version_name_suffix, title, plugin_id):
        suffix_line = f'applicationIdSuffix = "{application_id_suffix}"' if application_id_suffix else ""
        return f"""
            create("{name}") {{
                dimension = "ocrProfile"
                {suffix_line}
                versionNameSuffix = "{version_name_suffix}"
                buildConfigField("String", "PLUGIN_ID", "\\\"{plugin_id}\\\"")
                resValue("string", "app_name", "{title}")
                resValue("string", "plugin_id", "{plugin_id}")
            }}
        """

    @staticmethod
    def gradle_with_flavors(base_package, plugin_variant, flavors):
        return f"""
            val globalApplicationId = "{base_package}"
            android {{
                defaultConfig {{
                    applicationId = globalApplicationId
                    resValue("string", "plugin_engine", "paddle-ocr")
                    resValue("string", "plugin_variant", "{plugin_variant}")
                }}
                flavorDimensions += "ocrProfile"
                productFlavors {{
                    {''.join(flavors)}
                }}
            }}
        """

    def assertAssetVariants(self, entry, expected_variants):
        asset_names = [asset["name"] for asset in entry["releases"][0]["assets"]]
        for expected in expected_variants:
            self.assertTrue(all(f"-{expected}-" in name for name in asset_names), asset_names)
        self.assertEqual(3, len(asset_names))


class PublishedHostDeferralTest(unittest.TestCase):
    """Entries whose latest release requires an unpublished host stay out of `items` (hosts up to 6.8.0 read only it)."""

    OWNER = "SuperMonster003"
    REPO = {"name": "AutoJs6-Plugin-Example", "owner": {"login": OWNER}, "default_branch": "main"}
    CEILING = 6640

    def test_compatible_latest_release_is_listed_without_reading_older_releases(self):
        releases = [self.release("v1.0.0", 1), self.release("v1.1.0", 2)]
        items, deferred, calls, _, _ = self.build(releases, {"v1.1.0": [("example.plugin", self.CEILING)]})
        self.assertEqual(["1.1.0"], self.versions(items))
        self.assertEqual([], deferred)
        self.assertEqual([("v1.1.0", "full")], calls)

    def test_newer_host_requirement_falls_back_to_the_newest_compatible_admitted_release(self):
        releases = [self.release("v1.0.0", 1), self.release("v1.2.0", 3), self.release("v1.1.0", 2)]
        catalog = {
            "v1.2.0": [("example.plugin", 6641)],
            "v1.1.0": [("example.plugin", 6641)],
            "v1.0.0": [("example.plugin", 6000)],
        }
        items, deferred, calls, out, _ = self.build(releases, catalog)
        self.assertEqual(["1.0.0"], self.versions(items))
        # The fallback carries the requirement of its own release, which is what the host applies to it.
        self.assertEqual(6000, items[0]["requiresHostVersion"])
        self.assertEqual(["1.2.0"], self.versions(deferred))
        self.assertEqual(6641, deferred[0]["requiresHostVersion"])
        # Releases that still require a newer host get the metadata-only pass: no APK or admission evidence is read.
        self.assertEqual([("v1.2.0", "full"), ("v1.1.0", "probe"), ("v1.0.0", "probe"), ("v1.0.0", "full")], calls)
        self.assertIn("Deferred example.plugin 1.2.0: requires host 6641 > published 6640; items lists 1.0.0 instead.", out)

    def test_package_without_a_compatible_release_is_only_deferred(self):
        releases = [self.release("v1.0.0", 1), self.release("v1.0.1", 2), self.release("v1.1.0", 3)]
        catalog = {tag: [("example.plugin", 6641)] for tag in ("v1.0.0", "v1.0.1", "v1.1.0")}
        items, deferred, calls, out, _ = self.build(releases, catalog)
        self.assertEqual([], items)
        self.assertEqual(["1.1.0"], self.versions(deferred))
        self.assertEqual([("v1.1.0", "full"), ("v1.0.1", "probe"), ("v1.0.0", "probe")], calls)
        self.assertIn("items lists no release", out)

    def test_fallback_without_admission_evidence_is_not_listed(self):
        releases = [self.release("v1.0.0", 1), self.release("v2.0.0", 2)]
        catalog = {"v2.0.0": [("example.plugin", 6641)], "v1.0.0": [("example.plugin", 6000, False)]}
        items, deferred, _, _, err = self.build(releases, catalog)
        self.assertEqual([], items)
        self.assertEqual(["2.0.0"], self.versions(deferred))
        self.assertIn("skip AutoJs6-Plugin-Example@v1.0.0 as the fallback of example.plugin: no admission manifest", err)

    def test_unbuildable_older_release_is_skipped_but_the_latest_release_still_fails_closed(self):
        releases = [self.release("v1.0.0", 1), self.release("v1.1.0", 2), self.release("v1.2.0", 3)]
        catalog = {
            "v1.2.0": [("example.plugin", 6641)],
            "v1.1.0": RuntimeError("unsupported legacy metadata"),
            "v1.0.0": [("example.plugin", 6000)],
        }
        items, _, _, _, err = self.build(releases, catalog)
        self.assertEqual(["1.0.0"], self.versions(items))
        self.assertIn("skip AutoJs6-Plugin-Example@v1.1.0 as a host-compatible fallback: unsupported legacy metadata", err)
        with self.assertRaisesRegex(RuntimeError, "unsupported legacy metadata"):
            self.build(releases, {**catalog, "v1.2.0": RuntimeError("unsupported legacy metadata")})

    def test_distributions_fall_back_independently_and_keep_their_order(self):
        releases = [self.release("v1.0.0", 1), self.release("v2.0.0", 2)]
        catalog = {
            "v2.0.0": [("example.plugin.a", 6641), ("example.plugin.b", self.CEILING)],
            "v1.0.0": [("example.plugin.a", 6000), ("example.plugin.b", 6000)],
        }
        items, deferred, _, _, _ = self.build(releases, catalog)
        self.assertEqual(
            [("example.plugin.a", "1.0.0"), ("example.plugin.b", "2.0.0")],
            [(item["packageName"], item["releases"][0]["versionName"]) for item in items],
        )
        self.assertEqual(["example.plugin.a"], [item["packageName"] for item in deferred])

    def test_fallback_order_uses_publication_date_and_ignores_drafts(self):
        releases = [
            self.release("v1.4.0", 1, published_at="2026-10-01T00:00:00Z"),
            self.release("v3.0.0", 9, published_at="2026-11-12T00:00:00Z", draft=True),
            self.release("v2.0.0", 3, published_at="2026-11-10T00:00:00Z"),
            self.release("v1.5.0-rc.1", 2, published_at="2026-11-05T00:00:00Z", prerelease=True),
        ]
        catalog = {
            "v2.0.0": [("example.plugin", 6641)],
            "v1.5.0-rc.1": [("example.plugin", 6000)],
            "v1.4.0": [("example.plugin", 6000)],
        }
        items, deferred, _, _, _ = self.build(releases, catalog)
        self.assertEqual(["1.5.0-rc.1"], self.versions(items))
        self.assertEqual(["2.0.0"], self.versions(deferred))

    def test_a_newer_release_without_a_version_tag_is_neither_listed_nor_a_fallback(self):
        releases = [
            self.release("v2.0.0", 1, published_at="2026-10-30T00:00:00Z"),
            self.release("libnode-26.13.0", 9, published_at="2026-12-04T00:00:00Z"),
            self.release("v2.1.0", 2, published_at="2026-11-04T00:00:00Z"),
        ]
        catalog = {"v2.1.0": [("example.plugin", 6641)], "v2.0.0": [("example.plugin", 6000)]}
        items, deferred, calls, _, _ = self.build(releases, catalog)
        self.assertEqual((["2.0.0"], ["2.1.0"]), (self.versions(items), self.versions(deferred)))
        self.assertNotIn("libnode-26.13.0", [tag for tag, _ in calls])
        items, deferred, calls, _, _ = self.build(releases, {"v2.1.0": [("example.plugin", 6640)]})
        self.assertEqual((["2.1.0"], []), (self.versions(items), deferred))
        self.assertEqual([("v2.1.0", "full")], calls)

    def test_a_repository_without_version_tags_is_skipped_and_fails_coverage(self):
        releases = [self.release("libnode-26.13.0", 9, published_at="2026-12-04T00:00:00Z")]
        items, deferred, calls, _, err = self.build(releases, {})
        self.assertEqual(([], [], []), (items, deferred, calls))
        self.assertIn("Warning: skip AutoJs6-Plugin-Example, latest release unavailable.", err)
        with self.assertRaisesRegex(RuntimeError, "no featured, published APK release: AutoJs6-Plugin-Example"):
            generator.validate_repository_coverage(items, ["AutoJs6-Plugin-Example"], deferred_items=deferred)

    def test_without_a_host_ceiling_or_requirement_the_latest_release_is_listed(self):
        releases = [self.release("v1.0.0", 1), self.release("v1.1.0", 2)]
        items, deferred, calls, _, _ = self.build(releases, {"v1.1.0": [("example.plugin", 6641)]}, host_ceiling=None)
        self.assertEqual((["1.1.0"], []), (self.versions(items), deferred))
        self.assertEqual([("v1.1.0", "full")], calls)
        items, deferred, _, _, _ = self.build(releases, {"v1.1.0": [("example.plugin", None)]})
        self.assertEqual((["1.1.0"], []), (self.versions(items), deferred))

    def test_published_host_file_is_strictly_validated(self):
        valid = {"schemaVersion": 1, "versionName": "6.8.0", "versionCode": 6640}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "published-host.json"
            path.write_text(json.dumps(valid), encoding="utf-8")
            self.assertEqual({"versionName": "6.8.0", "versionCode": 6640}, generator.load_published_host(path))
            for invalid in (
                {**valid, "schemaVersion": 2},
                {**valid, "schemaVersion": True},
                {key: value for key, value in valid.items() if key != "versionCode"},
                {**valid, "maxVersionCode": 6641},
                {**valid, "versionCode": 0},
                {**valid, "versionCode": "6640"},
                {**valid, "versionCode": True},
                {**valid, "versionName": ""},
                {**valid, "versionName": " 6.8.0"},
                {**valid, "versionName": "6.8.0 Alpha5"},
            ):
                with self.subTest(invalid=invalid):
                    path.write_text(json.dumps(invalid), encoding="utf-8")
                    with self.assertRaises(RuntimeError):
                        generator.load_published_host(path)
        # The checked-in file must stay loadable; CI generation reads it on every run.
        self.assertGreater(generator.load_published_host(generator.DEFAULT_PUBLISHED_HOST)["versionCode"], 0)

    def test_published_host_release_check_only_warns(self):
        host = {"versionName": "6.8.0", "versionCode": 6640}
        with patch.object(generator, "api_json", return_value={"tag_name": "v6.8.0"}) as request:
            self.assertIsNone(generator.published_host_release_warning(host))
            self.assertEqual("https://api.github.com/repos/SuperMonster003/AutoJs6/releases/latest", request.call_args.args[0])
        with patch.object(generator, "api_json", return_value={"tag_name": "v6.8.1"}):
            warning = generator.published_host_release_warning(host)
            self.assertIn("published-host.json records AutoJs6 6.8.0 (6640)", warning)
            self.assertIn("latest published AutoJs6 release is v6.8.1", warning)
        with patch.object(generator, "api_json", return_value={"message": "Not Found"}):
            self.assertIn("release is unknown", generator.published_host_release_warning(host))
        for failure in (HTTPError("https://example.test", 403, "Forbidden", {}, None), URLError("offline")):
            with self.subTest(failure=failure), patch.object(generator, "api_json", side_effect=failure):
                self.assertIn("Cannot read the latest published AutoJs6 release", generator.published_host_release_warning(host))

    def test_payload_lists_deferred_entries_after_items(self):
        payload = generator.build_payload(
            [{"packageName": "listed"}],
            deferred_items=[{"packageName": "deferred"}],
            published_host={"versionName": "6.8.0", "versionCode": 6640},
        )
        self.assertEqual(["schemaVersion", "source", "repository", "publishedHost", "items", "deferredItems"], list(payload))
        self.assertEqual(2, payload["schemaVersion"])
        self.assertEqual({"versionName": "6.8.0", "versionCode": 6640}, payload["publishedHost"])

    def test_repository_coverage_counts_deferred_entries(self):
        required = ["AutoJs6-Plugin-Example"]
        entry = self.covered_entry("example.plugin")
        generator.validate_repository_coverage([], required, deferred_items=[entry])
        generator.validate_repository_coverage([entry], required, deferred_items=[entry])
        with self.assertRaisesRegex(RuntimeError, "Deferred plugin entries contain duplicate"):
            generator.validate_repository_coverage([], required, deferred_items=[entry, entry])
        with self.assertRaisesRegex(RuntimeError, "no featured, published APK release"):
            generator.validate_repository_coverage([], required, deferred_items=[{**entry, "featured": False}])

    def test_main_writes_deferred_entries_with_catalog_presentation(self):
        entry = self.covered_entry("io.github.example.deferred")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "published-host.json").write_text(
                json.dumps({"schemaVersion": 1, "versionName": "6.8.0", "versionCode": 6640}), encoding="utf-8"
            )
            (root / "required.json").write_text(json.dumps(["AutoJs6-Plugin-Example"]), encoding="utf-8")
            argv = [
                "generate_official_plugin_index.py",
                "--output", str(root / "index.json"),
                "--published-host", str(root / "published-host.json"),
                "--required-repositories", str(root / "required.json"),
                "--native-cache", str(root / "cache"),
            ]
            with patch("sys.argv", argv), \
                    patch.object(generator, "published_host_release_warning", return_value="host 6.8.1 is out"), \
                    patch.object(generator, "fetch_official_repos", return_value=[self.REPO]), \
                    patch.object(generator, "build_repository_entries", return_value=([], [entry])) as build, \
                    redirect_stdout(io.StringIO()) as out:
                self.assertEqual(0, generator.main())
            payload = json.loads((root / "index.json").read_text(encoding="utf-8"))
        self.assertEqual(6640, build.call_args.kwargs["host_ceiling"])
        self.assertIn("::warning title=Published AutoJs6 host::host 6.8.1 is out", out.getvalue())
        self.assertIn("Indexed AutoJs6-Plugin-Example: 0 distributions, 1 deferred", out.getvalue())
        self.assertEqual([], payload["items"])
        self.assertEqual({"versionName": "6.8.0", "versionCode": 6640}, payload["publishedHost"])
        deferred = payload["deferredItems"][0]
        self.assertEqual("io.github.example.deferred", deferred["packageName"])
        self.assertTrue(deferred["forceIgnoreLocalIcon"])
        self.assertEqual("transparent", deferred["iconBackgroundColor"])

    def build(self, releases, catalog, host_ceiling=CEILING):
        """Run build_repository_entries on fake releases; catalog maps a tag to (package, requiresHostVersion[, admitted])."""
        calls = []

        def build_entries(*, release, admission_root, native_cache, **_):
            tag = release["tag_name"]
            full = admission_root is not None
            calls.append((tag, "full" if full else "probe"))
            self.assertEqual(full, native_cache is not None)
            spec = catalog[tag]
            if isinstance(spec, Exception):
                raise spec
            return [
                self.entry(package, tag.removeprefix("v"), requires, admitted=full and (rest[0] if rest else True))
                for package, requires, *rest in spec
            ]

        with patch.object(generator, "api_json_list", return_value=releases), \
                patch.object(generator, "fetch_release_sources", side_effect=lambda owner, repo, release, branch: {"release": release}), \
                patch.object(generator, "build_entries_from_release", side_effect=build_entries), \
                redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            items, deferred = generator.build_repository_entries(
                self.REPO,
                admission_root=Path("release-manifests"),
                native_cache=Path(".cache/native-alignment"),
                host_ceiling=host_ceiling,
            )
        return items, deferred, calls, out.getvalue(), err.getvalue()

    @staticmethod
    def release(tag, release_id, *, published_at=None, **extra):
        return {"id": release_id, "tag_name": tag, "published_at": published_at or f"2026-11-{release_id:02d}T00:00:00Z", **extra}

    @staticmethod
    def entry(package, version, requires, *, admitted):
        asset = {"name": f"{package}-v{version}-universal.apk"}
        if admitted:
            asset.update(sha256="a" * 64, signerSha256=["b" * 64])
        entry = {"packageName": package, "releases": [{"versionName": version, "assets": [asset]}]}
        if requires is not None:
            entry["requiresHostVersion"] = requires
        return entry

    def covered_entry(self, package):
        return {
            "packageName": package,
            "repository": {"owner": self.OWNER, "name": "AutoJs6-Plugin-Example"},
            "requiresHostVersion": 6641,
            "releases": [{"versionName": "1.0.0", "assets": [{"name": "example.apk"}]}],
        }

    @staticmethod
    def versions(entries):
        return [entry["releases"][0]["versionName"] for entry in entries]


class AndroidStringEscapeTest(unittest.TestCase):
    """parse_strings_xml returns the text a released APK carries, as AAPT2 compiles <string> resources."""

    BS = "\\"

    @staticmethod
    def strings(body):
        return generator.parse_strings_xml(
            '<resources xmlns:xliff="urn:oasis:names:tc:xliff:document:1.2">' + body + "</resources>"
        )

    def compiled(self, value):
        return self.strings(f'<string name="s">{value}</string>').get("s")

    def test_each_escape_stands_for_its_character(self):
        bs = self.BS
        cases = {
            f"d{bs}'anciens": "d'anciens",
            f"{bs}\"bun{bs}\"": '"bun"',
            f"{bs}@string/name": "@string/name",
            f"{bs}?attr/name": "?attr/name",
            f"{bs}#1": "#1",
            f"C:{bs}{bs}temp": "C:" + bs + "temp",
            f"line{bs}nnext": "line" + chr(10) + "next",
            f"a{bs}tb": "a" + chr(9) + "b",
            f"{bs}u00e9t{bs}u00C9": chr(0xE9) + "t" + chr(0xC9),
            f"{bs}x{bs}%": "x%",
        }
        for source, expected in cases.items():
            with self.subTest(source=source):
                self.assertEqual(expected, self.compiled(source))

    def test_unicode_escape_edge_cases_follow_aapt2(self):
        bs = self.BS
        # The string ends before four digits: the digits read so far make the code point.
        self.assertEqual("A", self.compiled(f"{bs}u41"))
        # A surrogate has no UTF-8 form, so AAPT2 writes nothing for it.
        self.assertEqual("ab", self.compiled(f"a{bs}ud83db"))
        # A trailing backslash is dropped.
        self.assertEqual("end", self.compiled(f"end{bs}"))

    def test_strings_aapt2_rejects_are_left_out(self):
        bs = self.BS
        values = self.strings(
            f'<string name="apostrophe">l\'ancien</string>'
            f'<string name="unicode">{bs}u00g1</string>'
            '<string name="ok">fine</string>'
        )
        self.assertEqual({"ok": "fine"}, values)

    def test_whitespace_folds_outside_quotes_and_is_kept_inside(self):
        nl = chr(10)
        self.assertEqual("a b c", self.compiled(f"  a   b{nl}        c  "))
        self.assertEqual("  a   b  ", self.compiled('"  a   b  "'))
        self.assertEqual("keep  this and fold", self.compiled('"keep  this" and   fold'))
        self.assertEqual("it's", self.compiled("\"it's\""))
        # &quot; reaches AAPT2 as a quote after XML decoding and toggles quoting the same way.
        self.assertEqual("x  y", self.compiled("&quot;x  y&quot;"))
        # A string that compiles to nothing is left out, as before.
        self.assertIsNone(self.compiled(f"   {nl}   "))

    def test_xml_entities_are_decoded_once(self):
        self.assertEqual("a & b < c", self.compiled("a &amp; b &lt; c"))
        self.assertEqual("&lt;tag&gt;", self.compiled("&amp;lt;tag&amp;gt;"))
        self.assertEqual("R&notes", self.compiled("R&amp;notes"))

    def test_xliff_and_spans_contribute_their_text(self):
        self.assertEqual(
            "Hello %1$s !",
            self.compiled(' Hello <xliff:g id="name" example="Bob">%1$s</xliff:g> ! '),
        )
        # With a span AAPT2 keeps the outer whitespace and restarts folding at each span boundary.
        self.assertEqual(" bold  text ", self.compiled("<b> bold </b> text "))

    def test_real_samples(self):
        bs = self.BS
        french = (
            f"Pour migrer d{bs}'anciens scripts Auto.js 4.x: les exécute avec le moteur Auto.js 4 embarqué "
            "pour comparer les résultats avec AutoJs6; inutile pour la plupart des utilisateurs"
        )
        self.assertEqual(
            "Pour migrer d'anciens scripts Auto.js 4.x: les exécute avec le moteur Auto.js 4 embarqué "
            "pour comparer les résultats avec AutoJs6; inutile pour la plupart des utilisateurs",
            self.compiled(french),
        )
        bun = (
            f"Put {bs}\"bun{bs}\"; alone on the first line of a JS or TS file, then run it from AutoJs6 as usual. "
            "Each run executes that single file only: npm dependencies are never auto-installed, "
            "and AutoJs6 built-in functions are not available inside Bun scripts."
        )
        self.assertEqual(
            "Put \"bun\"; alone on the first line of a JS or TS file, then run it from AutoJs6 as usual. "
            "Each run executes that single file only: npm dependencies are never auto-installed, "
            "and AutoJs6 built-in functions are not available inside Bun scripts.",
            self.compiled(bun),
        )
        bun_zh = f"在 JS 或 TS 文件第一行单独写上 {bs}\"bun{bs}\";, 然后照常从 AutoJs6 运行该文件."
        self.assertEqual("在 JS 或 TS 文件第一行单独写上 \"bun\";, 然后照常从 AutoJs6 运行该文件.", self.compiled(bun_zh))

    def test_strings_without_escapes_are_unchanged(self):
        for value in (
            "Lua 5.4 runtime for AutoJs6 scripts.",
            "为 AutoJs6 提供 OpenCV 图像处理能力 (images 模块)",
            "Возможности: 100% (beta), a/b, C++ & co.",
            "تشغيل سكربتات AutoJs6",
        ):
            with self.subTest(value=value):
                self.assertEqual(value, self.compiled(value.replace("&", "&amp;")))


if __name__ == "__main__":
    unittest.main()
