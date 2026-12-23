"""Import the web analytics dashboards into an OpenSearch UI workspace through the Saved Objects API."""
import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any
from typing import Dict
from typing import List
from typing import Optional

import boto3  # type: ignore
import requests
from botocore.auth import SigV4Auth  # type: ignore
from botocore.awsrequest import AWSRequest  # type: ignore
from botocore.exceptions import BotoCoreError  # type: ignore
from botocore.exceptions import ClientError  # type: ignore

SIGNING_NAME = "opensearch"
DEFAULT_EXPORT_FILE = "config/opensearch-ui/export.ndjson"
REQUEST_TIMEOUT_SECONDS = 120


class DashboardImportError(Exception):
    """Base class for errors raised while importing dashboards."""


class ExportFileError(DashboardImportError):
    """The export file is missing or is not a saved-objects export."""


class ApplicationNotFoundError(DashboardImportError):
    """The OpenSearch UI application could not be found or its endpoint could not be read."""


class WorkspaceNotFoundError(DashboardImportError):
    """The workspace could not be found or listed."""


class DataSourceNotFoundError(DashboardImportError):
    """No single data source matches."""


class OpenSearchUiRequestError(DashboardImportError):
    """The OpenSearch UI application answered a request with an error status."""


class ImportRejectedError(DashboardImportError):
    """The Saved Objects API reported that the import did not succeed."""


class DashboardImporter:
    """Imports an OpenSearch Dashboards saved-objects export into an OpenSearch UI workspace.

    The application endpoint comes from the AWS OpenSearch API, the data source from the workspace's
    Saved Objects API, and every request is signed with SigV4 (service ``opensearch``). The calling
    role must be a workspace collaborator with Read and write or Admin permission.

    Attributes:
        export_file (Path): Saved-objects export (NDJSON) to import.
        region (str): AWS region of the application.
        profile (Optional[str]): AWS profile used for credentials.
        application_name (Optional[str]): Name of the OpenSearch UI application, used to look up its endpoint.
        endpoint (Optional[str]): Application host. When set, no AWS lookup is made.
        workspace_id (Optional[str]): Workspace ID, as shown in the browser URL ``/w/<workspace-id>/``.
        workspace_name (Optional[str]): Workspace name, used to look up its ID when no ID is given.
        data_source (Optional[str]): Data source title or ID. Not needed when the workspace has only one.
    """

    def __init__(
        self,
        export_file: Path,
        region: str,
        profile: Optional[str] = None,
        application_name: Optional[str] = None,
        endpoint: Optional[str] = None,
        workspace_id: Optional[str] = None,
        workspace_name: Optional[str] = None,
        data_source: Optional[str] = None,
    ) -> None:
        """Initialize the importer with the target and the export to import."""
        self.export_file = export_file
        self.region = region
        self.profile = profile
        self.application_name = application_name
        self.endpoint = endpoint
        self.workspace_id = workspace_id
        self.workspace_name = workspace_name
        self.data_source = data_source
        self._session: Any = None

    def _boto_session(self) -> Any:
        """Return the boto3 session, creating it on first use."""
        if self._session is None:
            self._session = boto3.Session(profile_name=self.profile, region_name=self.region)
        return self._session

    def read_export(self) -> Dict[str, int]:
        """Check the export file and count its saved objects by type.

        Returns:
            Dict[str, int]: Number of objects per saved-object type. The trailing export summary line is ignored.

        Raises:
            ExportFileError: If the file is missing, a line is not JSON, or it holds no saved objects.
        """
        if not self.export_file.is_file():
            raise ExportFileError(f"Export file not found: {self.export_file}")
        counts: Counter = Counter()
        with open(self.export_file, encoding="utf-8") as handle:
            for number, line in enumerate(handle, start=1):
                if not line.strip():
                    continue
                try:
                    saved_object = json.loads(line)
                except json.JSONDecodeError as error:
                    raise ExportFileError(f"{self.export_file} line {number} is not valid JSON: {error}") from error
                if isinstance(saved_object, dict) and "type" in saved_object:
                    counts[saved_object["type"]] += 1
        if not counts:
            raise ExportFileError(f"{self.export_file} holds no saved objects")
        return dict(counts)

    def resolve_endpoint(self) -> str:
        """Find the application host.

        Returns:
            str: The host name, without a scheme.

        Raises:
            ApplicationNotFoundError: If neither an endpoint nor a known application name is available.
        """
        if self.endpoint:
            return self._host(self.endpoint)
        if not self.application_name:
            raise ApplicationNotFoundError("Set the application name or the application endpoint.")
        try:
            client = self._boto_session().client("opensearch")
            token: Optional[str] = None
            while True:
                kwargs: Dict[str, Any] = {"nextToken": token} if token else {}
                page = client.list_applications(**kwargs)
                for summary in page.get("applicationSummaries", []):
                    if summary.get("name") == self.application_name:
                        return self._host(client.get_application(id=summary["id"])["endpoint"])
                token = page.get("nextToken")
                if not token:
                    break
        except (BotoCoreError, ClientError) as error:
            raise ApplicationNotFoundError(f"Could not read the application from AWS: {error}") from error
        raise ApplicationNotFoundError(f"No OpenSearch UI application named {self.application_name} in {self.region}")

    @staticmethod
    def _host(value: str) -> str:
        """Reduce a URL or host to the host name."""
        host = value.strip()
        for scheme in ("https://", "http://"):
            if host.startswith(scheme):
                host = host[len(scheme) :]
        return host.split("/")[0]

    def _send(
        self, method: str, url: str, body: Optional[bytes] = None, headers: Optional[Dict[str, str]] = None
    ) -> requests.Response:
        """Send a SigV4-signed request and return the response.

        The application checks the signature against the hash of an empty payload and does not sign the
        Content-Type header, which is what ``curl --aws-sigv4`` sends for a form upload. The request is signed
        that way, and the body and the extra headers are attached afterwards. Signing a hash of the real body
        is rejected with HTTP 401.

        Args:
            method (str): HTTP method.
            url (str): Full request URL.
            body (Optional[bytes]): Request body, sent but not part of the signature.
            headers (Optional[Dict[str, str]]): Extra headers, such as Content-Type, sent but not signed.

        Raises:
            OpenSearchUiRequestError: If the application answers with an error status or cannot be reached.
        """
        credentials = self._boto_session().get_credentials()
        if credentials is None:
            raise OpenSearchUiRequestError("No AWS credentials found. Sign in first, for example with aws sso login.")
        request = AWSRequest(method=method, url=url, data=b"", headers={"osd-xsrf": "true"})
        SigV4Auth(credentials, SIGNING_NAME, self.region).add_auth(request)
        try:
            response = requests.request(
                method,
                url,
                data=body,
                headers={**dict(request.headers), **(headers or {})},
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
        except requests.RequestException as error:
            raise OpenSearchUiRequestError(f"{method} {url} failed: {error}") from error
        if not response.ok:
            raise OpenSearchUiRequestError(
                f"{method} {url} returned HTTP {response.status_code}: {response.text[:500]}"
            )
        return response

    def resolve_workspace(self, host: str) -> str:
        """Return the workspace ID, looking it up by name when no ID was given.

        Args:
            host (str): Application host.

        Raises:
            WorkspaceNotFoundError: If neither an ID nor a name was given, or the name does not match one workspace.
        """
        if self.workspace_id:
            return self.workspace_id
        if not self.workspace_name:
            raise WorkspaceNotFoundError("Set the workspace ID (from the browser URL /w/<workspace-id>/) or its name.")
        try:
            response = self._send(
                "POST",
                f"https://{host}/api/workspaces/_list",
                body=json.dumps({"perPage": 100, "page": 1}).encode(),
                headers={"Content-Type": "application/json"},
            )
            workspaces = response.json().get("result", {}).get("workspaces", [])
        except (OpenSearchUiRequestError, ValueError) as error:
            raise WorkspaceNotFoundError(
                f"Could not list workspaces ({error}). Pass the workspace ID from the browser URL instead."
            ) from error
        matches = [w["id"] for w in workspaces if w.get("name") == self.workspace_name]
        if len(matches) != 1:
            names = ", ".join(sorted(str(w.get("name")) for w in workspaces)) or "none"
            raise WorkspaceNotFoundError(
                f"{len(matches)} workspaces named {self.workspace_name}. Workspaces found: {names}"
            )
        return str(matches[0])

    def resolve_data_source(self, host: str, workspace_id: str) -> Dict[str, str]:
        """Find the data source to attach the imported objects to.

        Args:
            host (str): Application host.
            workspace_id (str): Workspace ID.

        Returns:
            Dict[str, str]: The data source ``id`` and ``title``.

        Raises:
            DataSourceNotFoundError: If the workspace has none, or the choice is ambiguous.
        """
        response = self._send(
            "GET", f"https://{host}/w/{workspace_id}/api/saved_objects/_find?type=data-source&per_page=100"
        )
        sources = [
            {"id": found["id"], "title": found.get("attributes", {}).get("title", "")}
            for found in response.json().get("saved_objects", [])
        ]
        if self.data_source:
            matches = [s for s in sources if self.data_source in (s["id"], s["title"])]
        else:
            matches = sources
        if len(matches) != 1:
            listing = ", ".join(f"{s['title']} ({s['id']})" for s in sources) or "none"
            raise DataSourceNotFoundError(
                f"Expected one data source, found {len(matches)}. Pass --data-source. Data sources: {listing}"
            )
        return matches[0]

    def import_export(self, host: str, workspace_id: str, data_source_id: str) -> Dict[str, Any]:
        """Upload the export, overwriting objects that already exist.

        Args:
            host (str): Application host.
            workspace_id (str): Workspace ID.
            data_source_id (str): Data source ID.

        Returns:
            Dict[str, Any]: The Saved Objects API result (success, successCount, errors).

        Raises:
            ImportRejectedError: If the API reports that the import was not successful.
        """
        url = (
            f"https://{host}/w/{workspace_id}/api/saved_objects/_import"
            f"?overwrite=true&dataSourceId={data_source_id}"
        )
        prepared = requests.Request(
            "POST", url, files={"file": (self.export_file.name, self.export_file.read_bytes(), "application/ndjson")}
        ).prepare()
        body = prepared.body if isinstance(prepared.body, bytes) else str(prepared.body).encode()
        response = self._send("POST", url, body=body, headers={"Content-Type": str(prepared.headers["Content-Type"])})
        result: Dict[str, Any] = response.json()
        if not result.get("success"):
            raise ImportRejectedError(f"Import was not successful: {json.dumps(result.get('errors', result))[:1000]}")
        return result


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    """Parse command-line arguments.

    Args:
        argv (Optional[List[str]]): Arguments to parse; defaults to sys.argv.

    Returns:
        argparse.Namespace: The parsed arguments.
    """
    parser = argparse.ArgumentParser(
        description="Import the dashboards export into an OpenSearch UI workspace.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    target = parser.add_argument_group("application")
    target.add_argument("--application-name", help="OpenSearch UI application name; its endpoint is read from AWS.")
    target.add_argument("--endpoint", help="Application host or URL. Skips the AWS lookup.")
    workspace = parser.add_argument_group("workspace")
    workspace.add_argument("--workspace-id", help="Workspace ID from the browser URL /w/<workspace-id>/.")
    workspace.add_argument("--workspace-name", help="Workspace name; its ID is looked up through the workspace API.")
    parser.add_argument("--data-source", help="Data source title or ID. Not needed if the workspace has only one.")
    parser.add_argument("--export-file", default=DEFAULT_EXPORT_FILE, help="Saved-objects export to import.")
    parser.add_argument("--region", default="us-west-2", help="AWS region of the application.")
    parser.add_argument("--profile", help="AWS profile. Sign in first, for example with aws sso login.")
    parser.add_argument("--dry-run", action="store_true", help="Resolve the target and read the file, then stop.")
    parser.add_argument("--yes", action="store_true", help="Import without asking for confirmation.")
    args = parser.parse_args(argv)
    if not (args.application_name or args.endpoint):
        parser.error("one of --application-name or --endpoint is required")
    if not (args.workspace_id or args.workspace_name):
        parser.error("one of --workspace-id or --workspace-name is required")
    return args


def run(args: argparse.Namespace) -> int:
    """Resolve the target, confirm, and import.

    Args:
        args (argparse.Namespace): Parsed arguments from parse_args().

    Returns:
        int: Process exit code: 0 on success or dry run, 1 if the import was declined.

    Raises:
        DashboardImportError: If any step fails.
    """
    importer = DashboardImporter(
        export_file=Path(args.export_file),
        region=args.region,
        profile=args.profile,
        application_name=args.application_name,
        endpoint=args.endpoint,
        workspace_id=args.workspace_id,
        workspace_name=args.workspace_name,
        data_source=args.data_source,
    )
    counts = importer.read_export()
    host = importer.resolve_endpoint()
    workspace_id = importer.resolve_workspace(host)
    data_source = importer.resolve_data_source(host, workspace_id)

    summary = ", ".join(f"{count} {kind}" for kind, count in sorted(counts.items()))
    print(f"Application:  {host}")
    print(f"Workspace:    {workspace_id}")
    print(f"Data source:  {data_source['title']} ({data_source['id']})")
    print(f"Export file:  {args.export_file} ({summary})")
    print("Existing objects with the same IDs are overwritten.")
    if args.dry_run:
        print("Dry run: nothing imported.")
        return 0
    if not args.yes and input("Import? [y/N] ").strip().lower() not in ("y", "yes"):
        print("Not imported.")
        return 1

    result = importer.import_export(host, workspace_id, data_source["id"])
    print(f"Imported {result.get('successCount', 0)} objects.")
    return 0


def main() -> None:
    """Run the importer from the command line and exit with its status."""
    try:
        sys.exit(run(parse_args()))
    except DashboardImportError as error:
        print(f"Error: {error}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
