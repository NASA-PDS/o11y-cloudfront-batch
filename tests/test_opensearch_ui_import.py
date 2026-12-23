"""Unit tests for the OpenSearch UI dashboard importer."""
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock
from unittest.mock import patch

from botocore.auth import SigV4Auth  # type: ignore
from botocore.awsrequest import AWSRequest  # type: ignore
from botocore.credentials import Credentials  # type: ignore
from botocore.exceptions import ClientError  # type: ignore

from pds.o11y_batch.opensearch_ui_import import ApplicationNotFoundError
from pds.o11y_batch.opensearch_ui_import import DashboardImporter
from pds.o11y_batch.opensearch_ui_import import DataSourceNotFoundError
from pds.o11y_batch.opensearch_ui_import import ExportFileError
from pds.o11y_batch.opensearch_ui_import import ImportRejectedError
from pds.o11y_batch.opensearch_ui_import import OpenSearchUiRequestError
from pds.o11y_batch.opensearch_ui_import import parse_args
from pds.o11y_batch.opensearch_ui_import import run
from pds.o11y_batch.opensearch_ui_import import WorkspaceNotFoundError

MODULE = "pds.o11y_batch.opensearch_ui_import"
HOST = "application-example.us-west-2.opensearch.amazonaws.com"


def write_export(directory: str, lines=None) -> Path:
    """Write a small saved-objects export and return its path."""
    path = Path(directory) / "export.ndjson"
    lines = lines or [
        {"type": "visualization", "id": "v1", "attributes": {"title": "V"}},
        {"type": "dashboard", "id": "d1", "attributes": {"title": "D"}},
        {"exportedCount": 2, "missingRefCount": 0, "missingReferences": []},
    ]
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n")
    return path


def response(payload, status=200):
    """Build a fake requests response."""
    fake = MagicMock()
    fake.ok = status < 400
    fake.status_code = status
    fake.text = json.dumps(payload)
    fake.json.return_value = payload
    return fake


def make_importer(export_file: Path, **overrides) -> DashboardImporter:
    """Build an importer with defaults for testing."""
    kwargs = dict(
        export_file=export_file,
        region="us-west-2",
        application_name="example-app",
        workspace_id="ws1",
    )
    kwargs.update(overrides)
    return DashboardImporter(**kwargs)


class TestReadExport(unittest.TestCase):
    """The export file is checked before anything is sent."""

    def test_counts_objects_by_type_and_ignores_the_summary_line(self):
        """The summary line has no type and is not counted."""
        with tempfile.TemporaryDirectory() as directory:
            counts = make_importer(write_export(directory)).read_export()
        self.assertEqual(counts, {"visualization": 1, "dashboard": 1})

    def test_missing_file_is_rejected(self):
        """A path that does not exist raises ExportFileError."""
        with self.assertRaises(ExportFileError):
            make_importer(Path("/nonexistent/export.ndjson")).read_export()

    def test_invalid_json_names_the_line(self):
        """A line that is not JSON is reported with its number."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "export.ndjson"
            path.write_text('{"type":"dashboard"}\nnot json\n')
            with self.assertRaisesRegex(ExportFileError, "line 2"):
                make_importer(path).read_export()

    def test_file_without_saved_objects_is_rejected(self):
        """A file with only a summary line holds nothing to import."""
        with tempfile.TemporaryDirectory() as directory:
            path = write_export(directory, [{"exportedCount": 0}])
            with self.assertRaises(ExportFileError):
                make_importer(path).read_export()


class TestResolveEndpoint(unittest.TestCase):
    """The application host comes from the endpoint argument or from AWS."""

    def test_endpoint_argument_is_reduced_to_a_host(self):
        """A URL is accepted and its scheme and path are dropped."""
        importer = make_importer(Path("x"), endpoint=f"https://{HOST}/app/home")
        self.assertEqual(importer.resolve_endpoint(), HOST)

    @patch(f"{MODULE}.boto3.Session")
    def test_looks_up_the_application_by_name_across_pages(self, session):
        """The application is found on a later page and its endpoint is read."""
        client = session.return_value.client.return_value
        client.list_applications.side_effect = [
            {"applicationSummaries": [{"name": "other", "id": "a1"}], "nextToken": "t"},
            {"applicationSummaries": [{"name": "example-app", "id": "a2"}]},
        ]
        client.get_application.return_value = {"endpoint": f"https://{HOST}"}
        self.assertEqual(make_importer(Path("x")).resolve_endpoint(), HOST)
        client.get_application.assert_called_once_with(id="a2")

    @patch(f"{MODULE}.boto3.Session")
    def test_unknown_application_name_is_reported(self, session):
        """A name that matches nothing raises ApplicationNotFoundError."""
        client = session.return_value.client.return_value
        client.list_applications.return_value = {"applicationSummaries": [{"name": "other", "id": "a1"}]}
        with self.assertRaises(ApplicationNotFoundError):
            make_importer(Path("x")).resolve_endpoint()

    @patch(f"{MODULE}.boto3.Session")
    def test_aws_errors_are_wrapped(self, session):
        """An AWS error, such as expired credentials, becomes ApplicationNotFoundError."""
        client = session.return_value.client.return_value
        client.list_applications.side_effect = ClientError({"Error": {"Code": "ExpiredToken"}}, "ListApplications")
        with self.assertRaises(ApplicationNotFoundError):
            make_importer(Path("x")).resolve_endpoint()

    def test_neither_name_nor_endpoint_is_rejected(self):
        """Without a name or an endpoint there is nothing to look up."""
        with self.assertRaises(ApplicationNotFoundError):
            make_importer(Path("x"), application_name=None).resolve_endpoint()


class TestResolveWorkspaceAndDataSource(unittest.TestCase):
    """The workspace and data source are resolved through the application."""

    def test_workspace_id_is_used_as_given(self):
        """An ID needs no request."""
        self.assertEqual(make_importer(Path("x")).resolve_workspace(HOST), "ws1")

    def test_workspace_without_id_or_name_is_rejected(self):
        """One of the two is required."""
        with self.assertRaises(WorkspaceNotFoundError):
            make_importer(Path("x"), workspace_id=None).resolve_workspace(HOST)

    def test_workspace_name_is_looked_up(self):
        """A name matching one workspace gives its ID."""
        importer = make_importer(Path("x"), workspace_id=None, workspace_name="Web Analytics")
        listing = {"result": {"workspaces": [{"id": "w9", "name": "Web Analytics"}, {"id": "w8", "name": "Other"}]}}
        with patch.object(importer, "_send", return_value=response(listing)) as send:
            self.assertEqual(importer.resolve_workspace(HOST), "w9")
        self.assertEqual(send.call_args.args[:2], ("POST", f"https://{HOST}/api/workspaces/_list"))

    def test_workspace_listing_failure_asks_for_the_id(self):
        """If the listing request fails, the error points to the ID option."""
        importer = make_importer(Path("x"), workspace_id=None, workspace_name="Web Analytics")
        with patch.object(importer, "_send", side_effect=OpenSearchUiRequestError("HTTP 404")):
            with self.assertRaisesRegex(WorkspaceNotFoundError, "workspace ID"):
                importer.resolve_workspace(HOST)

    def test_single_data_source_is_chosen_without_a_name(self):
        """A workspace with one data source needs no --data-source."""
        importer = make_importer(Path("x"))
        found = {"saved_objects": [{"id": "ds1", "attributes": {"title": "domain"}}]}
        with patch.object(importer, "_send", return_value=response(found)) as send:
            self.assertEqual(importer.resolve_data_source(HOST, "ws1"), {"id": "ds1", "title": "domain"})
        self.assertIn("/w/ws1/api/saved_objects/_find?type=data-source", send.call_args.args[1])

    def test_data_source_is_matched_by_title_or_id(self):
        """Either the title or the ID selects a data source."""
        found = {
            "saved_objects": [
                {"id": "ds1", "attributes": {"title": "one"}},
                {"id": "ds2", "attributes": {"title": "two"}},
            ]
        }
        for choice in ("two", "ds2"):
            importer = make_importer(Path("x"), data_source=choice)
            with patch.object(importer, "_send", return_value=response(found)):
                self.assertEqual(importer.resolve_data_source(HOST, "ws1")["id"], "ds2")

    def test_ambiguous_data_source_lists_the_choices(self):
        """Several data sources and no choice is an error that lists them."""
        found = {
            "saved_objects": [
                {"id": "ds1", "attributes": {"title": "one"}},
                {"id": "ds2", "attributes": {"title": "two"}},
            ]
        }
        importer = make_importer(Path("x"))
        with patch.object(importer, "_send", return_value=response(found)):
            with self.assertRaisesRegex(DataSourceNotFoundError, "one \\(ds1\\)"):
                importer.resolve_data_source(HOST, "ws1")


class TestSendAndImport(unittest.TestCase):
    """Requests are signed for the opensearch service, and the import result is checked."""

    @patch(f"{MODULE}.requests.request")
    @patch(f"{MODULE}.SigV4Auth")
    @patch(f"{MODULE}.boto3.Session")
    def test_requests_are_signed_for_the_opensearch_service(self, session, sigv4, request):
        """The signer is built for the opensearch signing name and region, and the signed headers are sent."""
        request.return_value = response({})
        importer = make_importer(Path("x"))
        importer._send("GET", f"https://{HOST}/status")
        credentials = session.return_value.get_credentials.return_value
        sigv4.assert_called_once_with(credentials, "opensearch", "us-west-2")
        sigv4.return_value.add_auth.assert_called_once()
        self.assertEqual(request.call_args.kwargs["headers"]["osd-xsrf"], "true")

    @patch(f"{MODULE}.requests.request")
    @patch(f"{MODULE}.boto3.Session")
    def test_signature_ignores_the_body_and_content_type(self, session, request):
        """The signature matches an empty-payload signature, as curl produces, and does not cover Content-Type."""
        credentials = Credentials("AKIAEXAMPLE", "secretexample", "tokenexample")
        session.return_value.get_credentials.return_value = credentials
        request.return_value = response({})
        url = f"https://{HOST}/w/ws1/api/saved_objects/_import?overwrite=true"
        moment = datetime(2026, 12, 23, 12, 0, 0)

        with patch("botocore.auth.get_current_datetime", return_value=moment):
            make_importer(Path("x"))._send(
                "POST", url, body=b"--boundary\r\nupload\r\n", headers={"Content-Type": "multipart/form-data"}
            )
            expected = AWSRequest(method="POST", url=url, data=b"", headers={"osd-xsrf": "true"})
            SigV4Auth(credentials, "opensearch", "us-west-2").add_auth(expected)

        sent = request.call_args.kwargs
        self.assertEqual(sent["headers"]["Authorization"], expected.headers["Authorization"])
        self.assertIn("SignedHeaders=host;osd-xsrf;x-amz-date;x-amz-security-token,", sent["headers"]["Authorization"])
        self.assertEqual(sent["headers"]["Content-Type"], "multipart/form-data")
        self.assertEqual(sent["data"], b"--boundary\r\nupload\r\n")

    @patch(f"{MODULE}.requests.request")
    @patch(f"{MODULE}.boto3.Session")
    def test_missing_credentials_are_reported(self, session, request):
        """No credentials means no request is sent."""
        session.return_value.get_credentials.return_value = None
        with self.assertRaisesRegex(OpenSearchUiRequestError, "credentials"):
            make_importer(Path("x"))._send("GET", f"https://{HOST}/status")
        request.assert_not_called()

    @patch(f"{MODULE}.requests.request")
    @patch(f"{MODULE}.SigV4Auth")
    @patch(f"{MODULE}.boto3.Session")
    def test_error_status_includes_the_response(self, session, sigv4, request):
        """A 403 raises with the status and the body, so the cause is visible."""
        request.return_value = response({"message": "Invalid workspace permission"}, status=403)
        with self.assertRaisesRegex(OpenSearchUiRequestError, "403.*Invalid workspace permission"):
            make_importer(Path("x"))._send("GET", f"https://{HOST}/status")

    def test_import_posts_the_file_with_overwrite_and_data_source(self):
        """The import URL carries the workspace, overwrite and data source, and the body holds the file."""
        with tempfile.TemporaryDirectory() as directory:
            importer = make_importer(write_export(directory))
            with patch.object(importer, "_send", return_value=response({"success": True, "successCount": 2})) as send:
                result = importer.import_export(HOST, "ws1", "ds1")
        self.assertEqual(result["successCount"], 2)
        method, url = send.call_args.args[:2]
        self.assertEqual(method, "POST")
        self.assertEqual(url, f"https://{HOST}/w/ws1/api/saved_objects/_import?overwrite=true&dataSourceId=ds1")
        self.assertIn(b'"type": "dashboard"', send.call_args.kwargs["body"])
        self.assertTrue(send.call_args.kwargs["headers"]["Content-Type"].startswith("multipart/form-data"))

    def test_unsuccessful_import_is_an_error(self):
        """A result with success false raises, with the errors in the message."""
        with tempfile.TemporaryDirectory() as directory:
            importer = make_importer(write_export(directory))
            failure = {"success": False, "errors": [{"id": "d1", "error": {"type": "missing_references"}}]}
            with patch.object(importer, "_send", return_value=response(failure)):
                with self.assertRaisesRegex(ImportRejectedError, "missing_references"):
                    importer.import_export(HOST, "ws1", "ds1")


class TestRun(unittest.TestCase):
    """The command resolves the target, then confirms before importing."""

    def args(self, export_file: Path, *extra: str):
        """Parse arguments for a run against a fixed endpoint and workspace."""
        return parse_args(["--endpoint", HOST, "--workspace-id", "ws1", "--export-file", str(export_file), *extra])

    def run_with(self, export_file: Path, *extra: str, answer: str = "y"):
        """Run with the requests mocked; return the exit code and the importer mock calls."""
        listing = {"saved_objects": [{"id": "ds1", "attributes": {"title": "domain"}}]}
        with patch.object(DashboardImporter, "_send", return_value=response(listing)), patch.object(
            DashboardImporter, "import_export", return_value={"success": True, "successCount": 2}
        ) as import_export, patch("builtins.input", return_value=answer), patch("builtins.print"):
            code = run(self.args(export_file, *extra))
        return code, import_export

    def test_dry_run_resolves_but_does_not_import(self):
        """A dry run stops after the target is shown."""
        with tempfile.TemporaryDirectory() as directory:
            code, import_export = self.run_with(write_export(directory), "--dry-run")
        self.assertEqual(code, 0)
        import_export.assert_not_called()

    def test_declined_confirmation_does_not_import(self):
        """Anything but yes cancels the import."""
        with tempfile.TemporaryDirectory() as directory:
            code, import_export = self.run_with(write_export(directory), answer="n")
        self.assertEqual(code, 1)
        import_export.assert_not_called()

    def test_confirmed_import_runs(self):
        """Answering yes imports with the resolved workspace and data source."""
        with tempfile.TemporaryDirectory() as directory:
            code, import_export = self.run_with(write_export(directory))
        self.assertEqual(code, 0)
        import_export.assert_called_once_with(HOST, "ws1", "ds1")

    def test_yes_skips_the_confirmation(self):
        """The yes option imports without asking."""
        with tempfile.TemporaryDirectory() as directory:
            with patch("builtins.input", side_effect=AssertionError("must not prompt")):
                listing = {"saved_objects": [{"id": "ds1", "attributes": {"title": "domain"}}]}
                with patch.object(DashboardImporter, "_send", return_value=response(listing)), patch.object(
                    DashboardImporter, "import_export", return_value={"success": True, "successCount": 2}
                ), patch("builtins.print"):
                    self.assertEqual(run(self.args(write_export(directory), "--yes")), 0)

    def test_arguments_require_an_application_and_a_workspace(self):
        """Missing target arguments exit with a usage error."""
        with patch("sys.stderr"):
            with self.assertRaises(SystemExit):
                parse_args(["--workspace-id", "ws1"])
            with self.assertRaises(SystemExit):
                parse_args(["--endpoint", HOST])


if __name__ == "__main__":
    unittest.main()
