"""
Azure AD synchronization utilities

Syncs Azure AD group members to DynamoDB table for intro matching.
"""

import logging
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from azure.identity import ClientSecretCredential
import boto3

from .emails import email_ref

LOG = logging.getLogger(__name__)

# Graph API: fail fast on a hung call (worker timeout is 900 s) and retry
# throttling/5xx, honouring Retry-After
GRAPH_TIMEOUT = 30

# Refuse to delete when more than this fraction of the stored users would go
MAX_DEPARTED_FRACTION = 0.2


def _graph_session() -> requests.Session:
    session = requests.Session()
    retry = Retry(
        total=3,
        backoff_factor=1,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET"],
        respect_retry_after_header=True,
    )
    session.mount("https://", HTTPAdapter(max_retries=retry))
    return session

def sync_azure_group(
    tenant_id: str,
    client_id: str,
    client_secret: str,
    group_id: str,
    dynamodb_table_name: str,
    dry_run: bool = False,
) -> int:
    """
    Sync Azure AD group members to DynamoDB table.
    
    Args:
        tenant_id: Azure tenant ID
        client_id: Azure app client ID
        client_secret: Azure app client secret
        group_id: Azure group ID to sync
        dynamodb_table_name: DynamoDB table to update
        dry_run: Refresh the member list but delete nobody; log who would go

    Returns:
        Number of departed users removed from DB (always 0 in a dry run)
    """
    try:
        # Authenticate with Azure AD
        credentials = ClientSecretCredential(
            tenant_id=tenant_id,
            client_id=client_id,
            client_secret=client_secret,
        )
        
        # Get access token for Microsoft Graph API
        token = credentials.get_token("https://graph.microsoft.com/.default")
        
        # Use Microsoft Graph API to get group members
        headers = {
            "Authorization": f"Bearer {token.token}",
            "Content-Type": "application/json",
        }
        
        # Get group members via Microsoft Graph (with pagination for large groups)
        # Include displayName for user records
        url = f"https://graph.microsoft.com/v1.0/groups/{group_id}/members?$select=mail,userPrincipalName,displayName&$top=999"
        members_data = []  # Store email and display name pairs
        session = _graph_session()
        
        while url:
            response = session.get(url, headers=headers, timeout=GRAPH_TIMEOUT)
            response.raise_for_status()
            
            data = response.json()
            
            for member in data.get("value", []):
                # Prefer mail, fall back to userPrincipalName
                email = member.get("mail") or member.get("userPrincipalName")
                display_name = member.get("displayName", "")
                if email:
                    members_data.append({
                        "email": email.lower(),
                        "display_name": display_name,
                    })
            
            # Handle pagination - get next page if exists
            url = data.get("@odata.nextLink")
        
        emails = [m["email"] for m in members_data]
        LOG.info(f"Synced {len(emails)} members from Azure AD group {group_id}")
        
        # A failed or wrong Graph answer must never wipe the table
        if not emails:
            LOG.error(
                f"Azure AD group {group_id} returned 0 members; leaving {dynamodb_table_name} untouched"
            )
            return 0

        # Update DynamoDB table
        dynamodb = boto3.resource("dynamodb")
        table = dynamodb.Table(dynamodb_table_name)
        
        # Store members list with 'email' as partition key (table schema requirement)
        table.put_item(
            Item={
                "email": "members",
                "active": True,
                "member_list": emails,
            }
        )
        
        # Create/update individual user records with display names
        for member in members_data:
            try:
                # Update display_name without overwriting weight
                table.update_item(
                    Key={"email": member["email"]},
                    UpdateExpression="SET display_name = :dn",
                    ExpressionAttributeValues={":dn": member["display_name"]},
                )
            except Exception as e:
                LOG.warning(f"Failed to update display_name for {email_ref(member['email'])}: {e}")
        
        LOG.info(f"Updated DynamoDB table {dynamodb_table_name} with {len(emails)} members")
        
        # Clean up departed users - remove weight records for users no longer in Azure
        current_members_set = set(emails)
        
        # Scan table for all user records (not the "members" record), with pagination
        existing: list[str] = []
        scan_kwargs = {
            "FilterExpression": "email <> :members",
            "ExpressionAttributeValues": {":members": "members"},
        }
        while True:
            scan_response = table.scan(**scan_kwargs)
            existing.extend(i["email"] for i in scan_response.get("Items", []) if i.get("email"))
            if not scan_response.get("LastEvaluatedKey"):
                break
            scan_kwargs["ExclusiveStartKey"] = scan_response["LastEvaluatedKey"]

        departed = [e for e in existing if e.lower() not in current_members_set]

        if existing and len(departed) > MAX_DEPARTED_FRACTION * len(existing):
            LOG.error(
                f"Refusing to delete {len(departed)} of {len(existing)} records from "
                f"{dynamodb_table_name}: more than {MAX_DEPARTED_FRACTION:.0%}. "
                "Check the Azure AD group before retrying."
            )
            return 0

        if dry_run:
            LOG.info(f"Dry run: would remove {len(departed)} departed user(s) from {dynamodb_table_name}")
            return 0

        for user_email in departed:
            table.delete_item(Key={"email": user_email})
            LOG.info(f"Removed departed user from DB: {email_ref(user_email)}")

        departed_count = len(departed)
        if departed_count > 0:
            LOG.info(f"Cleaned up {departed_count} departed users from {dynamodb_table_name}")
        
        return departed_count  # Return for Slack notification
        
    except Exception as e:
        LOG.error(f"Failed to sync Azure AD group: {e}", exc_info=True)
        raise
