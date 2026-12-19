import os
import random
import string
import traceback
import requests
import json
import hashlib
import re
from datetime import datetime

import ckan.model as model
import ckan.logic as logic
from ckan.plugins import toolkit
from ckan.authz import is_sysadmin
from ckan.lib.munge import munge_title_to_name
from ckan.lib.dictization.model_dictize import package_dictize
from ckanext.ndpcatalogadditions.keycloak_token import get_user_info
from flask import request, jsonify
from ckanext.ndpcatalogadditions.package_validation import ndp_package_validate

# STAC integration
from .ckan_to_stac_migration import save_to_stac, STAC_ENABLED
from .prestac_migration import migrate_prestac_resources

server_url = os.getenv('CKANEXT__KEYCLOAK__REDIRECT_URI')
ckan_url = server_url.replace('/user/sso_login', '')
ckan_url = ckan_url.replace('catalog2', 'catalog')

api_key = os.getenv('CKANEXT__NDPCATALOGADDITIONS__API_KEY')
headers = {
    'Authorization': api_key,
    'Content-Type': 'application/json'
}

site_url = os.getenv('CKAN_SITE_URL')
email_secret = os.getenv('email_secret')

NDP_KEYCLOAK_API_URL = os.getenv('NDP_KEYCLOAK_API_URL', 'https://idp.nationaldataplatform.org/api')
TEST_CLIENT = os.getenv('NDP_CLIENT', 'NDP_CLIENT')
SECRET = os.getenv('NDP_SECRET')

POP_SECRET_TOKEN = os.getenv('CKANEXT__NDPCATALOGADDITIONS__POP_SECRET_TOKEN')

# Solr Indexing Configuration
# SOLR_INDEX_URL = os.getenv('SOLR_INDEX_URL', 'http://awesome-compute.sdsc.edu:8081/v1/ckan-api/add_to_index')
SOLR_INDEX_URL = os.getenv('SOLR_INDEX_URL', 'http://awesome-compute.sdsc.edu:9091/v1/ckan-api/secure/add_to_index')

# Contextual Insights Pipeline Configuration
CONTEXTUAL_INSIGHTS_URL = os.getenv(
    'CONTEXTUAL_INSIGHTS_URL',
    'https://vdc-192.chpc.utah.edu/testddapi/pipelines/trigger'
)
CONTEXTUAL_INSIGHTS_USERNAME = os.getenv('CONTEXTUAL_INSIGHTS_USERNAME', 'utah_university')
CONTEXTUAL_INSIGHTS_PASSWORD = os.getenv('CONTEXTUAL_INSIGHTS_PASSWORD')

def post_request(api_url, endpoint, data, headers=None):
    url = f"{api_url}{endpoint}"
    response = requests.post(url, json=data, headers=headers)
    if response.status_code == 200:
        logger.info(f"response.text: {response.text}")

        # Check if response has content and is valid JSON
        if not response.text.strip():
            raise ValueError("Error: Empty response received")
        try:
            return response.json()
        except requests.exceptions.JSONDecodeError as e:
            raise ValueError(f"Error: Invalid JSON response. Content: {response.text[:200]}...")
    else:
        raise ValueError(f"Failed to access {url}: {response.text}")
    
def get_request(api_url, endpoint, headers=None):
    url = f"{api_url}{endpoint}"
    response = requests.get(url, headers=headers)
    return response.json()

def delete_request(api_url, endpoint, data=None, headers=None):
    url = f"{api_url}{endpoint}"
    resp = requests.request("DELETE", url, json=data, headers=headers)
    return resp.json()


def generate_random_password(length=32):
    characters = string.ascii_letters + string.digits + string.punctuation
    return ''.join(random.choice(characters) for i in range(length))


def is_reviewer():
    # Get the Authorization header
    auth_header = request.headers.get('Authorization')

    # Extract the Bearer Token if the header exists
    if auth_header and auth_header.startswith('Bearer '):
        bearer_token = auth_header[len('Bearer '):]
    else:
        raise ValueError('Missing or invalid KeyCloak token')

    user_info = get_user_info(bearer_token)
    return "data_approver" in user_info['roles']


def is_admin():
    # Get the Authorization header
    auth_header = request.headers.get('Authorization')
    
    # Extract the Bearer Token if the header exists
    if auth_header and auth_header.startswith('Bearer '):
        bearer_token = auth_header[len('Bearer '):]
    else:
        raise ValueError('Missing or invalid KeyCloak token')

    user_info = get_user_info(bearer_token)
    return "ndp_admin" in user_info['roles']


def get_or_create_user():

    # Get the Authorization header
    auth_header = request.headers.get('Authorization')

    # Extract the Bearer Token if the header exists
    if auth_header and auth_header.startswith('Bearer '):
        bearer_token = auth_header[len('Bearer '):]
    else:
        raise ValueError('Missing or invalid KeyCloak token')
    user_info = get_user_info(bearer_token)
    
    username = user_info['username'].replace('.', '_').replace('@', '_')
    # user = model.User.get(username)
    user = model.User.by_email(user_info['email'])
    if not user:
        # Create a new user
        user = model.User(name=username, email=user_info['email'])
        user.fullname = user_info['name']
        user.password = generate_random_password()
        user.state = model.State.ACTIVE
        model.Session.add(user)
        model.Session.commit()
    return user


def process_user_and_organization(user, org_name, capacity='editor'):
    organization = model.Group.get(munge_title_to_name(org_name))
    if not organization:
        # Check remote site                                                                                                                                                  
        data = { 'id': org_name }
        response = requests.post(f'{ckan_url}/api/3/action/organization_show', headers=headers, json=data)
        if response.status_code == 200:
            remote_organization = response.json()['result']
            organization = model.Group.get(remote_organization['name'])
            if not organization:
                del remote_organization['id']
                organization = model.Group(name=remote_organization['name'],
                                           title=remote_organization['title'],
                                           description=remote_organization['description'],
                                           type='organization',
                                           is_organization=True)
                model.Session.add(organization)
                model.Session.commit()
        else:
            # Create the organization object
            organization = model.Group(name=munge_title_to_name(org_name),
                                       title=org_name,
                                       description="Created by admin when creating a new dataset" if capacity=='editor' else 'Created by POP',
                                       type='organization',
                                       is_organization=True)
            model.Session.add(organization)
            model.Session.commit()

    # Check if member already exists
    existing_member = model.Session.query(model.Member).filter(
        model.Member.group_id == organization.id,
        model.Member.table_id == user.id,
        model.Member.table_name == 'user'
    ).first()
    
    if not existing_member: 
        member = model.Member(group=organization, table_id=user.id, table_name='user', capacity=capacity)
        model.Session.add(member)
        model.Session.commit()
        
    return organization


def get_or_create_remote_user(username, email, fullname):

    user_show_url = f'{ckan_url}/api/3/action/user_show'
    response = requests.get(user_show_url, headers=headers, params={'id': username})
    
    if response.status_code == 200:
        user_info = response.json()['result']
        return user_info
    
    elif "Not Found" in response.text:
        # create a new user account
        api_url = f'{ckan_url}/api/3/action/user_create'

        # User information
        data = {
            'name': username,
            'email': email,
            'fullname': fullname,
            'password': generate_random_password(),    
        }

        # Make the API request
        response = requests.post(api_url, data=json.dumps(data), headers=headers)

        # Check the response
        if response.status_code == 200:
            new_user = response.json()['result']
            return new_user
        else:
            raise ValueError(f"Error creating user: {response.text}")
    else:
        raise ValueError(f"Failed to retrieve user info: {response.text}")


def process_remote_user_and_organization(remote_user, organization):
    
    data = { 'id': organization.name }
    response = requests.post(f'{ckan_url}/api/3/action/organization_show', headers=headers, json=data)
    if response.status_code == 200:
        remote_organization = response.json()['result']
    else:
        # create a new organization in the remote CKAN
        org_data = {
            "name": organization.name,
            "title": organization.title,
            "description": organization.description
        }
        response = requests.post(f'{ckan_url}/api/3/action/organization_create', headers=headers, json=org_data)
        if response.status_code == 200:
            remote_organization = response.json()['result']
        else:
            raise ValueError(f"Failed to create organization: {response.text}")
    
    # add the user as an editor to the remote organization
    member_data = {
        'id': remote_organization['id'],
        'username': remote_user['name'],
        'role': 'editor'
    }
    response = requests.post(f'{ckan_url}/api/3/action/organization_member_create', headers=headers, json=member_data)
    if response.status_code != 200 or not response.json().get('success'):
        raise ValueError(f"Failed to add user to organization: {response.text}")

    return remote_organization


def ensure_creator_can_edit(username, package):
    # Moving a dataset to another org leaves its creator without edit rights, so add the
    # creator as an editor of the dataset's current org unless they can already edit there
    owner_org = package.get('owner_org')
    if not owner_org:
        return

    remote_user = get_remote_user(username)
    if remote_user.get('sysadmin'):
        return

    response = requests.post(f'{ckan_url}/api/3/action/member_list', headers=headers,
                             json={'id': owner_org, 'object_type': 'user'})
    if response.status_code != 200 or not response.json().get('success'):
        raise ValueError(f"Failed to list organization members: {response.text}")

    # Never overwrite an existing editor or admin role (organization_member_create would demote an admin)
    for user_id, _, capacity in response.json()['result']:
        if user_id == remote_user['id'] and capacity.lower() in ('editor', 'admin'):
            return

    member_data = {
        'id': owner_org,
        'username': remote_user['name'],
        'role': 'editor'
    }
    response = requests.post(f'{ckan_url}/api/3/action/organization_member_create', headers=headers, json=member_data)
    if response.status_code != 200 or not response.json().get('success'):
        raise ValueError(f"Failed to add user to organization: {response.text}")
    logger.info(f"Added creator {remote_user['name']} as editor of organization {owner_org} for package {package['id']}")


def create_api_token(username):
    api_url = f'{ckan_url}/api/3/action/api_token_create'
    data = {
        'name': 'dataset_token',
        'user': username
    }
    response = requests.post(api_url, data=json.dumps(data), headers=headers)
    if response.status_code == 200:
        new_token = response.json()['result']['token']
        return new_token
    else:
        raise ValueError(f"Error creating API token: {response.text}")


def delete_api_token(token):
    api_url = f'{ckan_url}/api/3/action/api_token_revoke'
    data = {
        'token': token,
    }
    response = requests.post(api_url, data=json.dumps(data), headers=headers)
    if response.status_code != 200:
        raise ValueError(f"Error creating API token: {response.text}")
    

def save_remote_dataset(remote_user, dataset):
    token = create_api_token(remote_user['name'])
    try:
        api_url = f"{ckan_url}/api/3/action/package_create"
        new_headers = {
            'Authorization': token,
            'Content-Type': 'application/json'
        }
        response = requests.post(api_url, data=json.dumps(dataset), headers=new_headers)
        if response.status_code == 200:
            created_package = response.json()['result']
            return created_package
        else:
            raise ValueError(f"Failed to create dataset: {response.text}   {json.dumps(dataset, indent=4)}")
    finally:
        delete_api_token(token)


def index_approved_dataset(dataset_id, ckan_api_token):
    """
    Call Solr indexing service to index an approved dataset.

    Args:
        dataset_id: The CKAN dataset ID (UUID) to index
        ckan_api_token: CKAN API token with read access to the dataset - the
            indexing service now needs this itself to fetch private packages
            (it does its own package_show call server-side).

    Returns:
        True if successful, False if failed (errors are logged but not raised)
    """
    try:
        headers = {'accept': 'application/json', 'Content-Type': 'application/json'}

        logger.info(f"Calling Solr index endpoint: {SOLR_INDEX_URL} for dataset {dataset_id}")
        response = requests.post(
            SOLR_INDEX_URL,
            headers=headers,
            json={'ckan_id': dataset_id, 'ckan_api_token': ckan_api_token},
            timeout=10
        )

        if response.status_code in [200, 201, 202]:
            logger.info(f"Successfully triggered Solr indexing for dataset: {dataset_id}")
            return True
        else:
            logger.warning(
                f"Solr indexing returned status {response.status_code} for dataset {dataset_id}: "
                f"{response.text}"
            )
            return False

    except requests.exceptions.Timeout:
        logger.error(f"Timeout calling Solr index endpoint for dataset: {dataset_id}")
        return False
    except requests.exceptions.RequestException as e:
        logger.error(f"Error calling Solr index endpoint for dataset {dataset_id}: {e}")
        return False
    except Exception as e:
        logger.error(f"Unexpected error indexing dataset {dataset_id}: {e}")
        return False


def start_contextual_insights_process(remote_dataset, remote_user):
    """
    Trigger the contextual insights pipeline for a dataset if enabled.

    If the dataset has 'enable_contextual_insight' = True in extras, sends a request
    to the contextual insights pipeline and saves the returned contextual_insight_id
    back to the CKAN dataset.

    Args:
        remote_dataset: The dataset dict saved to remote CKAN
        remote_user: The remote user dict (contains API key for CKAN updates)

    Returns:
        True if process completed (successfully or gracefully failed),
        False only if critical errors occurred that should halt the workflow
    """
    try:
        # Check if contextual insights is enabled for this dataset
        extras = remote_dataset.get('extras', [])
        enable_contextual_insight = False

        for extra in extras:
            if extra.get('key') == 'enable_contextual_insight':
                # Check if the value is a boolean true or string "true"
                value = extra.get('value')
                if value is True or (isinstance(value, str) and value.lower() == 'true'):
                    enable_contextual_insight = True
                break

        if not enable_contextual_insight:
            logger.info(f"Contextual insights not enabled for dataset {remote_dataset.get('id')}, skipping.")
            return True

        dataset_id = remote_dataset.get('id')
        logger.info(f"Triggering contextual insights pipeline for dataset: {dataset_id}")

        # Prepare the request with basic authentication
        url = CONTEXTUAL_INSIGHTS_URL
        auth = (CONTEXTUAL_INSIGHTS_USERNAME, CONTEXTUAL_INSIGHTS_PASSWORD)
        headers = {'Content-Type': 'application/json'}

        # Send the dataset metadata as JSON
        logger.info(f"Calling contextual insights endpoint: {url}")
        response = requests.post(
            url,
            json=remote_dataset,
            headers=headers,
            auth=auth,
            timeout=30
        )

        if response.status_code in [200, 201, 202]:
            response_data = response.json()
            contextual_insight_id = response_data.get('contextual_insight_id')
            dashboard_url = response_data.get('Dashboard')

            if contextual_insight_id:
                logger.info(
                    f"Received contextual_insight_id: {contextual_insight_id} "
                    f"for dataset: {dataset_id}"
                )

                # Save the contextual_insight_id back to CKAN dataset
                # Add it to extras - modify remote_dataset directly for package_update
                remote_dataset['extras'].append({
                    'key': 'contextual_insight_id',
                    'value': contextual_insight_id
                })

                # Prepare the update request to update the dataset
                # NOTE: Using package_update instead of package_patch because package_patch
                # is broken on the formal CKAN (returns AttributeError)
                update_url = f"{ckan_url}/api/3/action/package_update"
                update_headers = {
                    'Authorization': api_key,
                    'Content-Type': 'application/json'
                }

                # Send the complete remote_dataset to preserve all fields
                update_data = remote_dataset

                logger.info(f"Updating dataset {dataset_id} with contextual_insight_id")
                update_response = requests.post(
                    update_url,
                    data=json.dumps(update_data),
                    headers=update_headers,
                    timeout=10
                )

                if update_response.status_code in [200, 201]:
                    logger.info(
                        f"Successfully saved contextual_insight_id to dataset: {dataset_id}"
                    )

                    # Add Dashboard URL as a resource if provided
                    if dashboard_url:
                        logger.info(f"Adding Dashboard URL as resource: {dashboard_url}")
                        resource_url = f"{ckan_url}/api/3/action/resource_create"
                        resource_data = {
                            'package_id': dataset_id,
                            'name': 'Contextual Insight Dashboard',
                            'url': dashboard_url,
                            'format': 'HTML',
                            'resource_type': 'file'
                        }

                        resource_response = requests.post(
                            resource_url,
                            data=json.dumps(resource_data),
                            headers=update_headers,
                            timeout=10
                        )

                        if resource_response.status_code in [200, 201]:
                            logger.info(
                                f"Successfully added Dashboard resource to dataset: {dataset_id}"
                            )
                        else:
                            logger.warning(
                                f"Failed to add Dashboard resource. "
                                f"Status: {resource_response.status_code}, "
                                f"Response: {resource_response.text}"
                            )

                    return True
                else:
                    logger.warning(
                        f"Failed to update dataset with contextual_insight_id. "
                        f"Status: {update_response.status_code}, "
                        f"Response: {update_response.text}"
                    )
                    # Don't fail the workflow - just log the warning
                    return True
            else:
                logger.warning(
                    f"Contextual insights response did not contain contextual_insight_id. "
                    f"Response: {response.text}"
                )
                return True
        else:
            logger.warning(
                f"Contextual insights pipeline returned status {response.status_code}. "
                f"Response: {response.text}"
            )
            # Don't fail the workflow - just log the warning
            return True

    except requests.exceptions.Timeout:
        logger.error(f"Timeout calling contextual insights endpoint for dataset: {remote_dataset.get('id')}")
        # Don't fail the workflow - just log the error
        return True
    except requests.exceptions.RequestException as e:
        logger.error(f"Error calling contextual insights endpoint: {e}")
        # Don't fail the workflow - just log the error
        return True
    except Exception as e:
        logger.error(f"Unexpected error in contextual insights process: {e}")
        # Don't fail the workflow - just log the error
        return True


def get_accept_notification_text(fullname, title, submit_date):
    return f"""
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Email</title>
</head>
<body style="font-family: Arial, sans-serif; line-height: 1.6; color: #333;">

    <p>Dear {fullname},</p>

    <p>Thank you for submitting your dataset, <strong>“{title},”</strong> to the National Data Platform (NDP) on {submit_date[:10]}.</p>

    <p>We are pleased to inform you that, after careful evaluation by our reviewers, your dataset meets the NDP acceptance criteria and has been recognized for its high quality. As a result, we are delighted to include it in the NDP Catalog.</p>

    <p>We sincerely appreciate your valuable contribution and hope you will continue to support the NDP by sharing more high-quality datasets in the future.</p>

    <p>Best regards,</p>

    <p>The NDP Team</p>

</body>
</html>
"""


def get_reject_notification_text(fullname, title, submit_date):
    return f"""
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Email Template</title>
</head>
<body style="font-family: Arial, sans-serif; line-height: 1.6; color: #333;">

    <p>Dear {fullname},</p>

    <p>Thank you for submitting your dataset, <strong>“{title}”</strong>, to the National Data Platform (NDP) on {submit_date[:10]}. We appreciate your time and effort in contributing to our platform.</p>

    <p>After a thorough review by our team, we regret to inform you that your dataset does not currently meet the NDP acceptance criteria. While we are unable to include it in the NDP Catalog at this time, we encourage you to review our guidelines and consider making revisions.</p>

    <p>We would be happy to review a revised submission, should you choose to update your dataset in line with our criteria. Your contributions are important to us, and we hope to see more of your work in the future.</p>

    <p>Best regards,</p>

    <p>The NDP Team</p>

</body>
</html>
"""


def send_email(email_address, email_text, subject="Your Dataset Submission to NDP"):
    # Define the URL and headers
    url = f'{site_url}/workspaces-api/email/send_email'
    headers = {
        'accept': 'application/json',
        'Content-Type': 'application/json',
    }

    # Define the data payload
    data = {
        "to_email": email_address,
        "subject": subject,      
        "body": email_text,         
        "secret": email_secret       
    }

    # Make the POST request
    response = requests.post(url, headers=headers, json=data)

    # Check the response
    if response.status_code != 200:
        raise ValueError(f"Failed to send email. {response.text}")


def send_creator_notification(creator, email_text, subject="Your Dataset Submission to NDP"):
    """
    Send an approve/reject notification about a dataset to its creator (GH issue #9).

    A person is emailed as before. An Endpoint's service user (ep-<config-id>) has no
    email, so the admins of the Endpoint's organization (who registered the Endpoint)
    are emailed instead. A failure there is logged, never raised, so it cannot undo
    an approval or rejection that has already happened.
    """
    if creator.email:
        send_email(creator.email, email_text, subject)
        return

    recipients = []
    if creator.about == f'{POP_ENDPOINT_USER_ABOUT_PREFIX}{creator.name}':
        organization = model.Group.get(creator.name)
        if organization is not None:
            admins = model.Session.query(model.User).join(
                model.Member, model.Member.table_id == model.User.id
            ).filter(
                model.Member.group_id == organization.id,
                model.Member.table_name == 'user',
                model.Member.capacity == 'admin',
                model.Member.state == 'active',
                model.User.state == model.State.ACTIVE,
            ).all()
            recipients = sorted({admin.email for admin in admins if admin.email})

    if not recipients:
        logger.warning(f"No email address to notify for creator {creator.name}; notification skipped")
        return
    for address in recipients:
        try:
            send_email(address, email_text, subject)
        except Exception as e:
            logger.error(f"Failed to notify {address} about a dataset of {creator.name}: {e}")


def add_or_update_ndp_creator_md5(dataset_json, md5_value):
    """
    Add or update the ndp_creator_md5 field in a CKAN dataset's extras.
    
    Args:
        dataset_json (dict): The CKAN dataset JSON object
        md5_value (str): The MD5 hash value to set
    
    Returns:
        dict: Updated dataset JSON
    """
    # Ensure extras array exists
    if 'extras' not in dataset_json:
        dataset_json['extras'] = []
    
    # Look for existing ndp_creator_md5 entry
    found = False
    for extra in dataset_json['extras']:
        if extra.get('key') == 'ndp_creator_md5':
            extra['value'] = md5_value
            found = True
            break
    
    # If not found, add new entry
    if not found:
        dataset_json['extras'].append({
            'key': 'ndp_creator_md5',
            'value': md5_value
        })
    
    return dataset_json


def validate_package():
    if request.method == 'POST':
        try:
            dataset_dict = request.get_json(silent=True)

            # validate the package                                                                                                                                         
            validation_result = ndp_package_validate(json.dumps(dataset_dict))
            if validation_result['errors']:
                logger.error(json.dumps(dataset_dict, indent=4))
                logger.error(f"validate package: {validation_result['errors']}")
                return f"{json.dumps(validation_result['errors'], indent=4)}", 422
            else:
                return "Valid"

        except Exception as e:
            traceback.print_exc()
            return f'Error: {str(e)}', 401

    return "Method not allowed", 405  # For unsupported methods   


def create_package():
    if request.method == 'POST':
        try:
            user = get_or_create_user()
            dataset_dict = request.get_json(silent=True)
            if 'owner_org' in dataset_dict.keys():
                organization = process_user_and_organization(user, dataset_dict['owner_org'])
                dataset_dict['owner_org'] = organization.name
            if not 'name' in dataset_dict.keys():
                dataset_dict['name'] = munge_title_to_name(dataset_dict['title'])

            # check if the name is used in NDP catalog
            data = { 'id': dataset_dict['name'] }
            response = requests.post(f'{ckan_url}/api/3/action/package_show', headers=headers, json=data)
            if response.status_code == 200:
                remote_package = response.json()
                if remote_package["result"]["state"] == "active":
                    raise ValueError(f"The dataset name is used in the NDP catalog: {dataset_dict['name']}.")

            # process the attributes related to the private dataset
            process_private_setting(dataset_dict, user.email)

            # save the creator info
            username, email, roles, user_id = get_username_from_keycloak_token()
            dataset_dict = add_or_update_ndp_creator_md5(dataset_dict, calculate_md5(user_id))
            
            context = {'user': user.name}
            dataset = logic.get_action('package_create')(context, dataset_dict)
            return dataset
        except Exception as e:
            traceback.print_exc()
            return f'Error: {str(e)}', 401

    return "Method not allowed", 405  # For unsupported methods


def preserve_ndp_creator_md5(dataset_dict, user_id):
    """
    Preserve the existing ndp_creator_md5 value when updating a dataset.
    Handles both id and name as dataset identifiers.
    
    Args:
        dataset_dict (dict): The dataset dictionary being updated
    
    Returns:
        dict: Modified dataset_dict with preserved ndp_creator_md5
    """
    # Try to get dataset identifier (prefer id over name)
    dataset_id = dataset_dict.get('id') or dataset_dict.get('name')
    if not dataset_id:
        logger.warning("No dataset id or name found in dataset_dict for preserving ndp_creator_md5")
        return dataset_dict
    
    try:
        # Get the existing dataset using admin context
        # package_show accepts both id and name
        context = {'ignore_auth': True}
        existing_dataset = logic.get_action('package_show')(context, {'id': dataset_id})
        
        # Find existing ndp_creator_md5
        existing_ndp_creator_md5 = None
        if 'extras' in existing_dataset:
            for extra in existing_dataset['extras']:
                if extra.get('key') == 'ndp_creator_md5':
                    existing_ndp_creator_md5 = extra.get('value')
                    break

        # Remove any ndp_creator_md5 from incoming data
        if 'extras' in dataset_dict:
            dataset_dict['extras'] = [
                extra for extra in dataset_dict['extras'] 
                if extra.get('key') != 'ndp_creator_md5'
            ]

        # Ensure extras array exists
        if 'extras' not in dataset_dict:
            dataset_dict['extras'] = []
                
        # If we found an existing value, preserve it
        if existing_ndp_creator_md5:
            # Add the preserved value
            dataset_dict['extras'].append({
                'key': 'ndp_creator_md5',
                'value': existing_ndp_creator_md5
            })
            
            logger.info(f"Preserved ndp_creator_md5: {existing_ndp_creator_md5} for dataset: {dataset_id}")
        else:
            logger.debug(f"No existing ndp_creator_md5 found for dataset: {dataset_id}")

            # Add the preserved value                                                                                                                               
            dataset_dict['extras'].append({
                'key': 'ndp_creator_md5',
                'value': calculate_md5(user_id)
            })                
            
    except logic.NotFound:
        logger.warning(f"Dataset not found when trying to preserve ndp_creator_md5: {dataset_id}")
    except Exception as e:
        logger.warning(f"Could not preserve ndp_creator_md5 for dataset {dataset_id}: {str(e)}")
    
    return dataset_dict


def check_package_ownership(user, package_id):
    """
    Check if the user is authorized to modify a package.

    Args:
        user: The current user object
        package_id: The package id or name to check

    Returns:
        tuple: (is_authorized: bool, error_message: str, status_code: int)
               If is_authorized is True, error_message and status_code will be None
    """
    if not package_id:
        return False, 'Package id or name is required.', 400

    try:
        context = {'ignore_auth': True}
        existing_package = logic.get_action('package_show')(context, {'id': package_id})

        # Check if user is system admin - they can update any package
        if user.sysadmin:
            return True, None, None

        # Check if the current user is the creator of the package
        if existing_package.get('creator_user_id') != user.id:
            return False, 'You are not authorized to update this package. Only the creator can update it.', 403

        return True, None, None

    except logic.NotFound:
        return False, f'Package with id/name "{package_id}" not found.', 404
    except logic.NotAuthorized:
        return False, 'You are not authorized to view this package.', 403


def update_package():
    if request.method == 'POST':
        try:
            user = get_or_create_user()
            dataset_dict = request.get_json(silent=True)

            # Check if the user is authorized to update the package
            package_id = dataset_dict.get('id') or dataset_dict.get('name')
            is_authorized, error_msg, status_code = check_package_ownership(user, package_id)
            if not is_authorized:
                return f'Error: {error_msg}', status_code

            # Preserve ndp_creator_md5
            username, email, roles, user_id = get_username_from_keycloak_token()
            dataset_dict = preserve_ndp_creator_md5(dataset_dict, user_id)
            logger.info(f"preserved result: {dataset_dict}")

            if 'owner_org' in dataset_dict.keys() and dataset_dict['owner_org']:
                organization = process_user_and_organization(user, dataset_dict['owner_org'])
                dataset_dict['owner_org'] = organization.name

            logger.info("Process private setting")
            process_private_setting(dataset_dict, user.email)

            context = {'user': user.name}
            result = logic.get_action('package_update')(context, dataset_dict)
            return result
        except Exception as e:
            traceback.print_exc()
            return f'Error: {str(e)}', 401

    return "Method not allowed", 405  # For unsupported methods


def delete_package():
    if request.method == 'POST':
        try:
            user = get_or_create_user()
            dataset_dict = request.get_json(silent=True)

            # Check if the user is authorized to delete the package
            package_id = dataset_dict.get('id') or dataset_dict.get('name')
            is_authorized, error_msg, status_code = check_package_ownership(user, package_id)
            if not is_authorized:
                return f'Error: {error_msg}', status_code

            # ignore_auth: check_package_ownership() above already performs the real
            # authorization check (sysadmin or creator); CKAN's own package_delete auth
            # would otherwise also require current org membership, which submitters lose
            # right after submitting (see remove_member() in create_package()).
            context = {'ignore_auth': True}
            logic.get_action('package_delete')(context, dataset_dict)
            return f"The package '{dataset_dict['id']}' is deleted."
        except Exception as e:
            return f'Error: {str(e)}', 401

    return "Method not allowed", 405  # For unsupported methods


def purge_package():
    if request.method == 'POST':
        try:
            user = get_or_create_user()
            dataset_dict = request.get_json(silent=True)
            context = {'user': user.id}
            logic.get_action('dataset_purge')(context, dataset_dict)
            return f"The package '{dataset_dict['id']}' is purged."
        except logic.NotAuthorized:
            return "Not authorized to purge this dataset", 401            
        except Exception as e:
            return f'Error: {str(e)}', 401

    return "Method not allowed", 405  # For unsupported methods


def filter_datasets_by_cndp(packages, cndp):
    if not cndp:
        return packages
    filtered = []
    for package in packages:
        extras = package.get('extras', [])
        cndp_extra = next((e for e in extras if e.get('key') == 'cndp'), None)
        if cndp_extra is None or cndp_extra.get('value') == cndp:
            filtered.append(package)
    return filtered


def list_my_packages():
    if request.method == 'POST' or request.method == 'GET':
        try:
            user = get_or_create_user()
            # ignore_auth: package_search's permission-label filtering only credits a
            # user with seeing a private dataset if they're currently a member of its
            # owner_org - but submitters are removed from the org right after
            # submitting (see remove_member() in create_package()), so they'd
            # otherwise lose visibility into their own submission. The query below is
            # already scoped to this user's own creator_user_id, so bypassing auth
            # here doesn't expose anyone else's datasets.
            context = {'ignore_auth': True}
            search_dict = {
                'q': f'creator_user_id:{user.id}',
                'include_private': True,
                'rows': 1000  
            }
            result = logic.get_action('package_search')(context, search_dict)

            package_list = result["results"]
            for package in package_list:
                creator_id = package.get('creator_user_id')
                if creator_id:
                    user = model.Session.query(model.User).filter(model.User.id == creator_id).first()
                    if user:
                        package['creator_fullname'] = user.fullname
                        package['creator_email'] = user.email
            cndp = request.args.get('cndp')
            result["results"] = filter_datasets_by_cndp(package_list, cndp)
            result["count"] = len(result["results"])
            return result
        
        except Exception as e:
            return f'Error: {str(e)}', 401

    return "Method not allowed", 405  # For unsupported methods


def list_my_reviewed_packages():
    if request.method == 'POST' or request.method == 'GET':
        try:
            user = get_or_create_user()
            deleted_datasets = model.Session.query(model.Package) \
                                            .filter(model.Package.state == 'deleted') \
                                            .filter(model.Package.creator_user_id == user.id) \
                                            .join(model.PackageExtra) \
                                            .filter(model.PackageExtra.key == 'approval_status') \
                                            .all()
            
            # Convert the result into the same format as package_search
            context = {'model': model, 'session': model.Session, 'user': user.id}
            package_dicts = [package_dictize(pkg, context) for pkg in deleted_datasets]

            # Convert the result into the same format as package_search
            result = {
                'count': len(package_dicts),
                'results': package_dicts,
                'facets': {},
                'search_facets': {}
            }
            return result
        except Exception as e:
            traceback.print_exc()
            return f'Error: {str(e)}', 401

    return "Method not allowed", 405  # For unsupported methods


def get_ndp_client_headers():
    # Log in to the NDP AAI API as the CKAN client
    ndp_client_token = post_request(NDP_KEYCLOAK_API_URL, "/client/login", {
        "client_id": TEST_CLIENT,
        "secret": SECRET,
    })["access_token"]

    return {
        "Authorization": f"Bearer {ndp_client_token}"
    }


def save_dataset_to_groups(allowed_groups, dataset_id):
    logger.info(f"Save the dataset id {dataset_id} as an attribute to the groups {allowed_groups}")

    if len(allowed_groups) == 0:
        return

    ndp_client_headers = get_ndp_client_headers()

    # The attribute endpoints take group paths, so resolve the group ids first
    group_names = get_request(NDP_KEYCLOAK_API_URL, f"/group/names?groupId={','.join(allowed_groups)}", headers=ndp_client_headers)
    logger.info(f"/group/names: {group_names}")

    for group_id in allowed_groups:
        if group_id in group_names:
            logger.info(f"Save the dataset id {dataset_id} to the group {group_names[group_id]}")
            add_attr_resp = post_request(NDP_KEYCLOAK_API_URL, "/attributes/add", {
                "groupName": group_names[group_id],
                "attributeName": "ckan_dataset_ids",
                "values": [dataset_id],
            }, headers=ndp_client_headers)
            logger.info(f"Add Attribute Response: {add_attr_resp}")


def delete_dataset_from_groups(allowed_groups, dataset_id):
    logger.info(f"Delete the dataset id {dataset_id} from the groups {allowed_groups}")

    if len(allowed_groups) == 0:
        return

    ndp_client_headers = get_ndp_client_headers()

    # The attribute endpoints take group paths, so resolve the group ids first
    group_names = get_request(NDP_KEYCLOAK_API_URL, f"/group/names?groupId={','.join(allowed_groups)}", headers=ndp_client_headers)
    logger.info(f"/group/names: {group_names}")

    for group_id in allowed_groups:
        if group_id in group_names:
            logger.info(f"Delete the dataset id {dataset_id} from the group {group_names[group_id]}")
            # "value" (singular) removes only this dataset id; without it the whole attribute is deleted
            delete_attr_resp = delete_request(NDP_KEYCLOAK_API_URL, "/attributes/delete", {
                "groupName": group_names[group_id],
                "attributeName": "ckan_dataset_ids",
                "value": dataset_id,
            }, headers=ndp_client_headers)
            logger.info(f"Delete Attribute Response: {delete_attr_resp}")

        
        
def approve_package():
    if request.method == 'POST':
        try:
            groups_param = request.args.get('catalogs', '')
            input_groups = [group.strip() for group in groups_param.split(',') if group.strip()] if groups_param else []
            logger.info(f"approve_package gets input_groups {input_groups}")            

            # validate user_groups
            if input_groups:
                try:
                    api_url = f"{ckan_url}/api/3/action/group_list_authz"
                    new_headers = {
                        'Authorization': api_key,
                        'Content-Type': 'application/json'
                    }
                    data_dict = {}
                    response = requests.post(api_url, data=json.dumps(data_dict), headers=new_headers)
            
                    if response.status_code == 200:
                        # Parse the JSON response
                        response_data = response.json()
                
                        # Filter the items
                        catalog_types = ["datahub_catalog", "user_catalog", "pathfinder_catalog"]
                        catalog_items = [item for item in response_data["result"] if item["type"] in catalog_types]
                        filtered_items = [item['name'] for item in response_data["result"] if item["type"] in catalog_types]
                        logger.info(f"filtered_items: {filtered_items}")

                        valid_groups = [name for name in input_groups if name in filtered_items]
                        logger.info(f"valid_groups: {valid_groups}")
                    
                        invalid_groups = [name for name in input_groups if name not in filtered_items]
                        logger.info(f"invalid_groups: {invalid_groups}")

                        if invalid_groups:
                            return f"Invalid groups: {invalid_groups}", 500
                    else:
                        raise ValueError(f"Failed to access groups: {response.text}")
                except Exception as e:
                    return jsonify({'error': f'Error: {str(e)}'}), 500

            user = get_or_create_user()
            dataset_dict = request.get_json(silent=True)

            # get the dataset with ignore_auth. Note that the reviewer may not has the permission to view this package if it is private
            context = {'ignore_auth': True}
            dataset = logic.get_action('package_show')(context, {'id': dataset_dict['id']})

            # A submitter may approve their own dataset only if it's private: private
            # datasets stay restricted to specific groups after approval (see the
            # save_dataset_to_groups() call below), never becoming publicly visible,
            # so self-approval here doesn't skip review for anything public-facing.
            is_own_private_submission = (
                dataset.get('private') and dataset.get('creator_user_id') == user.id
            )

            if not user.sysadmin and not is_reviewer() and not user.name == 'klin_sdsc_edu' \
                    and not is_own_private_submission:
                return f"Not authorized to approve this dataset.", 401

            # actions in the production catalog
            #    1. find the creator and the owner_org of the dataset
            #    2. create a user for the creator if doesn't exist
            #    3. create a organization for the owner_org if doesn't exists
            #    4  add the creator as an editor to the owner_org
            #    5. create the dataset

            if dataset['state'] == 'deleted':
                return f"The dataset '{dataset['name']}' was already deleted. Can not approve it.", 401
                
            creator_user_id = dataset['creator_user_id']

            # create a remote user if doesn't exist
            creator = model.User.get(creator_user_id)
            creator_name = creator.name
            email = creator.email
            fullname = creator.fullname
            # An Endpoint's service user has no email, but production CKAN requires a
            # unique one: use a placeholder that can't receive mail (GH issue #9)
            remote_email = email or f'{creator_name}@endpoint.ndp.invalid'
            remote_user = get_or_create_remote_user(creator_name, remote_email, fullname)

            # create a remote organization if doesn't exist and add the remote user as an editor
            remote_organization = None
            if 'owner_org' in dataset.keys() and dataset['owner_org']:
                organization = model.Group.get(dataset['owner_org'])
                remote_organization = process_remote_user_and_organization(remote_user, organization)

            # delete dataset id
            del dataset['id']
            
            # delete the creator_user_id
            del dataset['creator_user_id'] 

            # change the owner_org id
            if remote_organization:
                dataset['owner_org'] = remote_organization['id']
                del dataset['organization']

            # delete package_id from each resource
            if 'resources' in dataset.keys():
                for resource in dataset['resources']:
                    del resource['package_id']
                    del resource['id']

            # ==== preSTAC -> production STAC migration ====
            # Any resource pointing at a preSTAC collection/item gets that collection
            # (and its items) moved to production STAC, and its url rewritten.
            migrate_prestac_resources(dataset, logger)
            # ==== End preSTAC migration ====

            # save the dataset to the remote CKAN
            remote_dataset = save_remote_dataset(remote_user, dataset)

            # ==== Contextual Insights Pipeline ====
            start_contextual_insights_process(remote_dataset, remote_user)
            # ==== End Contextual Insights Pipeline ====

            # ==== Solr Indexing ====
            index_approved_dataset(remote_dataset['id'], api_key)
            # ==== End Solr Indexing ====

            # ==== STAC Registration (if enabled and dataset has spatial+temporal coverage) ====
            if STAC_ENABLED and organization:
                save_to_stac(dataset, organization, logger)
            # ==== End STAC Registration ====

            # if this dataset is private, save the id of the remote_dataset as an attribute of all groups in the existingGroupIds
           
            if 'private' in remote_dataset.keys() and remote_dataset['private']:
                try:
                    # get allowed groups
                    allowed_groups = get_allowed_groups(remote_dataset)
                    logger.info(f"Found the allowed_groups: {allowed_groups}")
                    save_dataset_to_groups(allowed_groups, remote_dataset['id'])
                except Exception as e:
                    logger.error(f"Failed to save dataset to groups (non-critical): {str(e)}")

            # action in the local catalog
            #    1. add the approval information to the dataset
            #    2. delete the dataset

            extras = dataset['extras']
            extras.append({'key': 'approval_status', 'value': 'approved'})
            # The submitter only knows this staging copy, so point it at the production
            # dataset; an Endpoint reads it to keep that dataset up to date
            extras.append({'key': APPROVED_PACKAGE_ID_EXTRA, 'value': remote_dataset['id']})
            extras.append({'key': 'approval_user', 'value': user.name})
            extras.append({'key': 'approval_time', 'value': datetime.now().isoformat()})
            update_dict = {
                'id': dataset_dict['id'],
                'extras': extras
            }
            logic.get_action('package_patch')(context, update_dict)

            # delete this dataset with ignore_auth context
            logic.get_action('package_delete')(context, dataset_dict)

            # send an accept notification
            title = dataset['title']
            submit_date = dataset['metadata_created']
            email_text = get_accept_notification_text(fullname, title, submit_date)
            email_subject = "Your Dataset Submission to NDP"
            # Special case: approved into ONLY the data_hub_fusion catalog -> rebrand NDP as FEDER in the notification
            if input_groups == ['data_hub_fusion']:
                email_text = email_text.replace('the National Data Platform (NDP)', 'FEDER')
                email_text = email_text.replace('NDP', 'FEDER')
                email_subject = email_subject.replace('NDP', 'FEDER')
            send_creator_notification(creator, email_text, email_subject)

            # handle adding this dataset into the catalog groups
            for group_name in input_groups:
                member_data = {
                    "id": group_name,
                    "object": remote_dataset['id'],
                    "object_type": "package",
                    "capacity": "group"
                }
            
                # get or create a remote user and create an api token
                token = create_api_token(remote_user['name'])
                logger.info(f"Create a token for: {remote_user['name']}")
            
                try:
                    old_group = None
                    for item in catalog_items:
                        if group_name == item['name']:
                            old_group = item
                            break
                    logger.info(f"prepare adding the dataset into the  group: {old_group}")
                        
                    # add the package to the group using the user token for pathfinder or datahub catalog
                    if old_group['type'] == 'pathfinder_catalog' or old_group['type'] == 'datahub_catalog':
                        api_url = f"{ckan_url}/api/3/action/member_create"
                        new_headers = {
                            'Authorization': api_key,
                            'Content-Type': 'application/json'
                        }
                        response = requests.post(api_url, data=json.dumps(member_data), headers=new_headers)
                        if response.status_code == 200:
                            pass
                        else:
                            raise ValueError(f"Failed to add dataset: {response.text}")
                    elif old_group['type'] == 'user_catalog':
                        api_url = f"{ckan_url}/api/3/action/member_create"
                        new_headers = {
                            'Authorization': token,
                            'Content-Type': 'application/json'
                        }
                        response = requests.post(api_url, data=json.dumps(member_data), headers=new_headers)
                        if response.status_code == 200:
                            pass
                        else:
                            raise ValueError(f"Failed to add dataset: {response.text}")
                    else:
                        raise ValueError(f"Not authorized to add a dataset")
                finally:
                    delete_api_token(token)

            return remote_dataset

        except logic.NotAuthorized:
            traceback.print_exc()
            return "Not authorized to approve this dataset.", 401            
        except Exception as e:
            traceback.print_exc()
            return f'Error: {str(e)}', 401

    return "Method not allowed", 405  # For unsupported methods
    


def reject_package():
    if request.method == 'POST':
        try:
            user = get_or_create_user()
            dataset_dict = request.get_json(silent=True)

            if not user.sysadmin and not is_reviewer():
                return "Not authorized to approve this dataset.", 401

            # fetch the dataset
            context = {'ignore_auth': True}
            dataset = logic.get_action('package_show')(context, {'id': dataset_dict['id']})

            # fetch the creator
            creator_user_id = dataset['creator_user_id']
            creator = model.User.get(creator_user_id)
            email = creator.email
            fullname = creator.fullname
            
            # Note that the reviewer may not has the permission to view this package if it is private
            context = {'ignore_auth': True}
            extras = dataset['extras']
            extras.append({'key': 'approval_status', 'value': 'rejected'})
            extras.append({'key': 'approval_user', 'value': user.name})
            extras.append({'key': 'approval_time', 'value': datetime.now().isoformat()})
            update_dict = {
                'id': dataset_dict['id'],
                'extras': extras
            }
            logic.get_action('package_patch')(context, update_dict)
            logic.get_action('package_delete')(context, {'id': dataset_dict['id']})

            # send a reject notification
            title = dataset['title']
            submit_date = dataset['metadata_created']
            send_creator_notification(creator, get_reject_notification_text(fullname, title, submit_date))

            return f"The dataset '{dataset_dict['id']}' is rejected and deleted."
        except logic.NotAuthorized:
            traceback.print_exc()
            return "Not authorized to approve this dataset.", 401            
        except Exception as e:
            traceback.print_exc()
            return f'Error: {str(e)}', 401

    return "Method not allowed", 405  # For unsupported methods


def list_all_packages():
    if request.method == 'POST' or request.method == 'GET':
        try:
            user = get_or_create_user()
            if not user.sysadmin and not is_reviewer():
                return "Not authorized to list all datasets.", 401

            context = {'user': 'ckan_admin', 'ignore_auth': True}
            search_dict = {
                'q': '*:*',
                'rows': 1000,
                'include_private': True 
            }
            results = logic.get_action('package_search')(context, search_dict)
            # return results
        
            package_list = results["results"]

            # packages = []
            for package in package_list:
                creator_id = package.get('creator_user_id')
                if creator_id:
                    user = model.Session.query(model.User).filter(model.User.id == creator_id).first()
                    if user:
                        package['creator_fullname'] = user.fullname
                        package['creator_email'] = user.email
                        # if package['creator_fullname'] and package['creator_email']:
                        #    packages.append(package)
            cndp = request.args.get('cndp')
            results["results"] = filter_datasets_by_cndp(package_list, cndp)
            results["count"] = len(results["results"])
            return results

            
            # Convert the result into the same format as package_search
            # result = {
            #    'count': len(packages),
            #    'results': packages,
            #    'facets': {},
            #    'search_facets': {}
            #}
            #return result

            
            return json.dumps(packages, indent=4)
            
        except Exception as e:
            traceback.print_exc()
            return f'Error: {str(e)}', 401

    return "Method not allowed", 405  # For unsupported methods


##################################################################

import logging

logger = logging.getLogger(__name__)

def get_username_from_keycloak_token():

    # Get the Authorization header
    auth_header = request.headers.get('Authorization')

    # Extract the Bearer Token if the header exists
    if auth_header and auth_header.startswith('Bearer '):
        bearer_token = auth_header[len('Bearer '):]
    else:
        raise ValueError('Missing or invalid KeyCloak token')


    """
    server_url = os.getenv('CKANEXT__KEYCLOAK__SERVER_URL')
    realm = os.getenv('CKANEXT__KEYCLOAK__REALM_NAME')
    client_id = "account"

    from ckanext.ndp.keycloak_token import verify_and_decode_token
    decoded_token = verify_and_decode_token(bearer_token, server_url, realm, client_id)
    logger.info(f"decoded_token: {decoded_token}")    
    """    
        
    user_info = get_user_info(bearer_token)
    username = user_info['username'].replace('.', '_').replace('@', '_')
    return username, user_info['email'], user_info['roles'], user_info['id']


def get_allowed_groups(package):
    allowed_groups = []
    if "extras" in package:
        extras = package["extras"]
        for extra in extras:
            if extra["key"] == 'existingGroupIds':
                allowed_groups = json.loads(extra["value"])
                break
    return allowed_groups

            
def is_user_in_groups(user_id, allowed_groups):
    logger.info(f"Check if {user_id} is in the groups {allowed_groups}")
    return bool(set(allowed_groups) & set(get_user_keycloak_groups(user_id)))


def get_user_keycloak_groups(user_id):
    logger.info(f"get_user_keycloak_groups: {user_id}")

    # The NDP AAI API looks up groups from the caller's own Keycloak token, not by user id
    auth_header = request.headers.get('Authorization')
    if auth_header and auth_header.startswith('Bearer '):
        bearer_token = auth_header[len('Bearer '):]
    else:
        raise ValueError('Missing or invalid KeyCloak token')

    user_info_resp = post_request(NDP_KEYCLOAK_API_URL, "/information", {"token": bearer_token})
    logger.info(f"/information groups: {user_info_resp.get('groups')}")

    group_ids = [group['id'] for group in user_info_resp.get('groups', [])]
    logger.info(f"groups this user belongs to: {group_ids}")
    return group_ids
    

def get_remote_user(username):
    user_show_url = f'{ckan_url}/api/3/action/user_show'
    response = requests.get(user_show_url, headers=headers, params={'id': username})
    if response.status_code == 200:
        user_info = response.json()['result']
        return user_info
    else:
        raise ValueError(f"Failed to retrieve user info: {username}")


def update_creator_fingerprint(data, fingerprint_value):
    # Check if extras exists
    if "extras" not in data:
        # If extras doesn't exist, create it with creator_fingerprint
        data["extras"] = [{"key": "creator", "value": fingerprint_value}]
    else:
        # If extras exists, check if creator_fingerprint is in it
        fingerprint_exists = False
        for item in data["extras"]:
            if item.get("key") == "creator":
                # Update existing fingerprint
                item["value"] = fingerprint_value
                fingerprint_exists = True
                break
                
        # If creator_fingerprint doesn't exist, add it
        if not fingerprint_exists:
            data["extras"].append({"key": "creator", "value": fingerprint_value})
    
    # Convert back to JSON string
    # logger.info(f"update_creator_fingerprint: {json.dumps(data)}")
    return data


def calculate_md5(input_string):
    # Convert string to bytes if it's not already
    if isinstance(input_string, str):
        input_bytes = input_string.encode('utf-8')
    else:
        input_bytes = input_string
        
    # Calculate MD5
    md5_hash = hashlib.md5()
    md5_hash.update(input_bytes)
    
    # Return hexadecimal representation
    return md5_hash.hexdigest()


def check_group_exists(client_list, path_json):
    """
    Check if the specified client, group, and optionally subgroup exist in the client list.
    Handles missing keys in path_json gracefully.
    
    Args:
        client_list (dict): The client list JSON structure
        path_json (dict): JSON with client, group, and optional subgroup keys
        
    Returns:
        bool: Success status
    """
    # Check if client_list is a valid dictionary
    if not isinstance(client_list, dict):
        return False
    
    # Validate required keys in path_json
    if not isinstance(path_json, dict):
        return False
    
    if "client" not in path_json:
        return False
    
    client_name = path_json.get("client")
    
    # Check if client exists
    if client_name not in client_list:
        return False
    
    client = client_list[client_name]
    
    # If only checking for client existence
    if "group" not in path_json:
        return True
    
    group_name = path_json.get("group")
    
    # Check if groups key exists and is a dictionary
    if "groups" not in client or not isinstance(client["groups"], dict):
        return False
    
    # Check if specific group exists
    if group_name not in client["groups"]:
        return False
    
    group = client["groups"][group_name]
    
    # If no subgroup specified, we've confirmed the group exists
    if "subgroup" not in path_json or path_json["subgroup"] is None:
        return True
    
    subgroup_name = path_json["subgroup"]
    
    # Check if subgroups key exists and is a dictionary
    if "subgroups" not in group or not isinstance(group["subgroups"], dict):
        return False
    
    # Check if specific subgroup exists
    if subgroup_name not in group["subgroups"]:
        return False
    
    # If we get here, the full path exists
    return True


def validate_groups(groups):
    logger.info(f"Validate groups: {groups}")

    if len(groups) == 0:
        return True
    
    ndp_client_headers = get_ndp_client_headers()

    group_names = get_request(NDP_KEYCLOAK_API_URL, f"/group/names?groupId={','.join(groups)}", headers=ndp_client_headers)
    logger.info(f"/group/names: {group_names}")

    if 'error' in group_names:
        raise ValueError(f"API request failed: {group_names['error']}")
    if '__errors__' in group_names:
        raise ValueError(str(group_names['__errors__']))
    return True
    
    
def process_private_setting(dataset_dict, email):
    if 'private' in dataset_dict.keys() and  dataset_dict['private']:
         # get allowed groups
        allowed_groups = get_allowed_groups(dataset_dict)
        logger.info(f"Found the allowed_groups: {allowed_groups}")

        # validate allowed groups
        validate_groups(allowed_groups)
        
    if (not 'private' in dataset_dict.keys() or not dataset_dict['private']) and "extras" in dataset_dict:
        # remove existingGroupIds if it is not private
        dataset_dict["extras"] = [item for item in dataset_dict["extras"] if item.get("key") != "existingGroupIds" ]


def delete_sensitive_extras(ckan_dataset_json):
    # Create a copy to avoid modifying the original
    modified_dataset = ckan_dataset_json.copy()
    
    # Check if extras exists
    if 'extras' in modified_dataset:
        # Filter out the specified keys
        sensitive_keys = ['existingGroupIds']
        modified_dataset['extras'] = [
            extra for extra in modified_dataset['extras'] 
            if extra['key'] not in sensitive_keys
        ]
    
    return modified_dataset


def my_prekan_package():
    if request.method == 'POST' or request.method == 'GET':
        # Get the ID parameter from the request                                                                                                                                
        id = toolkit.request.args.get('id')
        if not id:
            return f'Error: Missing required parameter: id', 401
        logger.info(f"Got get_my_prekan_package request: {id}")

        try:
            user = get_or_create_user()
            dataset_dict = request.get_json(silent=True)            
            context = {'user': user.id}
            package = logic.get_action('package_show')(context, {"id": id})

            if "private" in package.keys() and package["private"]:
                logger.info("requested is private")
                # check if the user is the creator or an admin
                try:
                    logger.info(f"Found ckan user id: {user.id}, sysadmin: {user.sysadmin}")
                    if (user.sysadmin or is_admin() or is_reviewer() or package["creator_user_id"] == user.id):
                        logger.info(f"The current user is { 'an admin' if user.sysadmin else 'the creator'}")
                        return package
                except:
                    traceback.print_exc()
                    pass
                
                # deny this user to access this package
                return f'Error: Unauthorized', 401
            else:
                return package
        except Exception as e:
            traceback.print_exc()
            return f'Error: {str(e)}', 400        
        
        return "OKAY"
    else:
        return "Method not allowed", 405  # For unsupported methods


def get_creator_name(package):
    creator_user_id = package.get('creator_user_id')
    if not creator_user_id:
        return None
    logger.info(f"creator_user_id: {creator_user_id}")

    api_url = f"{ckan_url}/api/3/action/user_show"
    headers = {
        'Authorization': api_key,
        'Content-Type': 'application/json'
    }
    params = {
        'id': creator_user_id
    }
    
    try:
        response = requests.get(api_url, headers=headers, params=params)
        logger.info(f"response: {response.text}")
        if response.status_code == 200:
            user_data = response.json()
            if user_data.get('success'):
                user = user_data['result']
                # Try fullname first, then display_name, finally username
                return (user.get('fullname') or 
                        user.get('display_name') or 
                        user.get('name'))
            else:
                logger.info(f"API error: {user_data.get('error')}")
                return None
        else:
            logger.info(f"HTTP error: {response.status_code}")
            return None
            
    except requests.RequestException as e:
        print(f"Request failed: {e}")
        return None

    
def get_approved_package():
    if request.method == 'POST' or request.method == 'GET':
        # Get the ID parameter from the request
        id = toolkit.request.args.get('id')
        if not id:
            return f'Error: Missing required parameter: id', 401
        logger.info(f"Got get_approved_package request: {id}")
        
        try:
            # Get the package from the given id
            package_show_url = f'{ckan_url}/api/3/action/package_show'
            response = requests.get(package_show_url, headers=headers, params={'id': id})
            if response.status_code == 200:
                package = response.json()['result']

                # add creator_name to the package
                creator_name = get_creator_name(package)
                logger.info(f"creator_name: {creator_name}")
                if creator_name:
                    package['creator_name'] = creator_name
                    
                if package["state"] == 'active':
                    if package["private"]:

                        logger.info(f"fetched package: {json.dumps(package, indent=4)}")
                        
                        # Get CKAN username
                        username, email, roles, user_id = get_username_from_keycloak_token()
                        logger.info(f"Got CKAN username and email and roles: {username}, {email}, {roles}")
            
                        # Check access permission by groups
                        allowed_groups = get_allowed_groups(package)
                        logger.info(f"Found the allowed_groups: {allowed_groups}")

                        # check if the user is the creator or an admin
                        try:
                            user = get_remote_user(username)
                            logger.info(f"Found ckan user id: {user['id']}, sysadmin: {user['sysadmin']}")
                            if (user['sysadmin'] or is_admin() or package["creator_user_id"] == user['id']):
                                logger.info(f"The current user is { 'an admin' if user['sysadmin'] else 'the creator'}")
                                return json.dumps(package, indent=4)
                        except:
                            # this user doesn't have a CKAN account
                            pass
                        
                        # check if the user is in the access control list
                        try:
                            if is_user_in_groups(user_id, allowed_groups):
                                logger.info("This user is in one of allowed groups")
                                package = delete_sensitive_extras(package)
                                return json.dumps(package, indent=4)
                            else:
                                logger.info("This user is not in any of allowed groups")
                        except:
                            traceback.print_exc()
                            pass

                        # deny this user to access this package
                        return f'Error: Unauthorized', 401
                        
                    else:
                        return json.dumps(package, indent=4)
                else:
                    return f'Error: the package is not active', 400
            return f"Not Found Error", 400
        except Exception as e:
            traceback.print_exc()
            return f'Error: {str(e)}', 400
        
    return "Method not allowed", 405  # For unsupported methods


def my_approved_packages():
    try:
        # Get CKAN username
        username, email, roles, id = get_username_from_keycloak_token()
        logger.info(f"Got CKAN username and email: {username}, {email}")

        # Get CKAN user
        try:
            user = get_remote_user(username)
            logger.info(f"Found ckan user id: {user['id']}")
        except:
            # this user doesn't have a CKAN account                                                                                                
            return "[]"
            
        # Search packages by creator_user_id
        package_search_url = f'{ckan_url}/api/3/action/package_search'
        response = requests.get(package_search_url,
                                headers=headers,
                                params={'fq': f"creator_user_id:{user['id']}",
                                        'include_private': True,
                                        'rows': 1000})
        if response.status_code == 200:
            packages = response.json()['result']
            cndp = request.args.get('cndp')
            packages["results"] = filter_datasets_by_cndp(packages.get("results", []), cndp)
            packages["count"] = len(packages["results"])
            return json.dumps(packages, indent=4)
        else:
            return response.text, 400
    except Exception as e:
            traceback.print_exc()
            return f'Error: {str(e)}', 400


def update_my_approved_package():
    if request.method == 'POST':
        try:
            dataset_dict = request.get_json(silent=True)
            logger.info(f"Update package: {dataset_dict['id'] if 'id' in dataset_dict else dataset_dict['name']}")

            # Get CKAN username
            username, email, roles, id = get_username_from_keycloak_token()
            logger.info(f"Got CKAN username and email: {username}, {email}")

            token = create_api_token(username)
            try:
                # should we allow to change a public dataset to a private dataset?
                api_url = f"{ckan_url}/api/3/action/package_update"
                new_headers = {
                    'Authorization': token,
                    'Content-Type': 'application/json'
                }

                # load the old dataset
                package_show_url = f'{ckan_url}/api/3/action/package_show'
                response = requests.get(package_show_url,
                                        headers=headers,
                                        params={'id': dataset_dict['id'] if 'id' in dataset_dict.keys() else dataset_dict['name']})
                if response.status_code == 200:
                    package = response.json()['result']
                    logger.info(f"load the existing dataset: {package}")

                    # Find existing ndp_creator_md5
                    existing_ndp_creator_md5 = None
                    if 'extras' in package:
                        for extra in package['extras']:
                            if extra.get('key') == 'ndp_creator_md5':
                                existing_ndp_creator_md5 = extra.get('value')
                                break

                    # Authorization: only the creator or an admin may edit this dataset (GH issue #5)
                    if not (existing_ndp_creator_md5 and existing_ndp_creator_md5 == calculate_md5(id)):
                        remote_user = get_remote_user(username)
                        if not (remote_user.get('sysadmin') or is_admin()):
                            return 'Error: Not authorized to edit this dataset', 403

                    # Only the verified creator gets edit rights restored on the dataset's current org
                    if existing_ndp_creator_md5 and existing_ndp_creator_md5 == calculate_md5(id):
                        ensure_creator_can_edit(username, package)

                        # If this edit is also moving the dataset to a different org, the
                        # creator needs editor rights there too, or CKAN's own package_update
                        # rejects the owner_org change under their token ("You cannot add a
                        # dataset to this organization") - they're usually not already a
                        # member of an org they've never used before.
                        new_owner_org = dataset_dict.get('owner_org')
                        if new_owner_org and new_owner_org != package.get('owner_org'):
                            ensure_creator_can_edit(username, {'id': package['id'], 'owner_org': new_owner_org})

                    # Remove any ndp_creator_md5 from incoming data
                    if 'extras' in dataset_dict:
                        dataset_dict['extras'] = [
                            extra for extra in dataset_dict['extras'] 
                            if extra.get('key') != 'ndp_creator_md5'
                        ]

                    # Ensure extras array exists
                    if 'extras' not in dataset_dict:
                        dataset_dict['extras'] = []
            
                    # If we found an existing value, preserve it
                    if existing_ndp_creator_md5:
                         # Add the preserved value
                        dataset_dict['extras'].append({
                            'key': 'ndp_creator_md5',
                            'value': existing_ndp_creator_md5
                        })
                        logger.info(f"Preserved ndp_creator_md5: {dataset_dict}")
                    else:
                        # Leave ndp_creator_md5 unset rather than stamping the caller's own id -
                        # a dataset with none is only editable by an admin (see the check above),
                        # and claiming it here would let that admin-only gate be won by whoever
                        # happens to edit it first. See GH issue #5.
                        logger.debug(f"No existing ndp_creator_md5 found for dataset; leaving unset")
                else:
                    return f'Error: failed to fecth the package', 400
                
                # validate allowed_groups
                process_private_setting(dataset_dict, email)

                # Org transfers reach here already covered: ensure_creator_can_edit() above
                # grants real editor membership on the destination org first, so this plain
                # call succeeds under the caller's own token without needing an admin-key
                # bypass (which let any editor move a dataset into any org - see GH issue #5).
                response = requests.post(api_url, data=json.dumps(dataset_dict), headers=new_headers)

                if response.status_code == 200:
                    updated_dataset = response.json()['result']

                    # Group sharing only after the update itself succeeded (GH issue #5) -
                    # previously this ran unconditionally, even if package_update then failed.
                    if 'private' in dataset_dict.keys() and dataset_dict['private']:
                        # new allowed_groups
                        allowed_groups = get_allowed_groups(dataset_dict)
                        logger.info(f"Found the new allowed_groups: {allowed_groups}")

                        # load the old dataset
                        old_allowed_groups = []
                        if package["state"] == 'active' and package["private"]:
                            old_allowed_groups = get_allowed_groups(package)
                            logger.info(f"Found the old allowed_groups: {old_allowed_groups}")

                            cancelled_groups  = list(set(old_allowed_groups) - set(allowed_groups))
                            logger.info(f"Need to remove {package['id']} from the groups {cancelled_groups}")
                            delete_dataset_from_groups(cancelled_groups, package['id'])

                        # save this dataset id to the new groups
                        save_dataset_to_groups(list(set(allowed_groups) - set(old_allowed_groups)), package['id'])

                    # ==== Solr Indexing ====
                    index_approved_dataset(updated_dataset['id'], api_key)
                    # ==== End Solr Indexing ====

                    return updated_dataset
                else:
                    raise ValueError(f"Failed to update dataset: {response.text}")
            finally:
                delete_api_token(token)
        except Exception as e:
            traceback.print_exc()
            return f'Error: {str(e)}', 400
    else:
        return "Method not allowed", 405


# ==== Endpoint access to its approved datasets ====
#
# An Endpoint publishes with the staging key from /ndp/get_ep_prekan_token, the API
# token of its service user ep-<config-id> on this (staging) CKAN. Approval copies the
# dataset to production under the same user and organization names, so the Endpoint
# can keep its own production datasets up to date with that key, through the two
# routes below. update_my_approved_package needs a person's Keycloak token, which an
# Endpoint does not have.

APPROVED_PACKAGE_ID_EXTRA = 'approved_package_id'


def get_endpoint_service_user():
    """
    The POP endpoint service user whose staging API token authenticates this request.

    Raises PermissionError when the Authorization header does not hold such a token:
    a person's Keycloak token, a person's API token or a sysadmin's are all refused.
    """
    from ckan.lib.api_token import get_user_from_token

    token = (request.headers.get('Authorization') or '').strip()
    if not token or token.startswith('Bearer '):
        raise PermissionError("Send the Endpoint's staging API key in the Authorization header")

    user = get_user_from_token(token)
    if user is None or user.state != model.State.ACTIVE:
        raise PermissionError('Invalid API key')

    organization = model.Group.get(user.name)
    if (user.sysadmin
            or user.about != f'{POP_ENDPOINT_USER_ABOUT_PREFIX}{user.name}'
            or organization is None
            or organization.description != 'Created by POP'):
        raise PermissionError('This key is not an Endpoint key')
    return user


def get_endpoint_remote_package(ep_user, package_id):
    """
    Read a production dataset and make sure it belongs to this Endpoint's organization.

    Raises PermissionError when the dataset is in another organization, and
    LookupError when it does not exist or is deleted.
    """
    response = requests.get(f'{ckan_url}/api/3/action/package_show',
                            headers=headers, params={'id': package_id})
    if response.status_code != 200:
        raise LookupError(f'Dataset {package_id} not found')
    package = response.json()['result']
    if package.get('state') != 'active':
        raise LookupError(f'Dataset {package_id} is deleted')

    organization = package.get('organization') or {}
    if organization.get('name') != ep_user.name:
        raise PermissionError('This dataset does not belong to this Endpoint')
    return package


def ep_update_approved_package():
    """
    Replace the metadata and resources of one of the Endpoint's approved datasets.

    Body: the dataset as for package_update, with "id" the production id (the
    approved_package_id extra of the staging copy). The dataset keeps its name,
    its organization and its creator fingerprint; resources are replaced.
    """
    if request.method != 'POST':
        return "Method not allowed", 405
    try:
        ep_user = get_endpoint_service_user()
        dataset_dict = request.get_json(silent=True) or {}
        if not dataset_dict.get('id'):
            return 'Error: Missing required field: id', 400
        package = get_endpoint_remote_package(ep_user, dataset_dict['id'])
    except PermissionError as e:
        return f'Error: {e}', 403
    except LookupError as e:
        return f'Error: {e}', 404

    try:
        dataset_dict['id'] = package['id']
        dataset_dict['name'] = package['name']
        dataset_dict['owner_org'] = package['owner_org']

        # The creator fingerprint is the plugin's, never the caller's
        existing_md5 = next((extra.get('value') for extra in package.get('extras', [])
                             if extra.get('key') == 'ndp_creator_md5'), None)
        dataset_dict['extras'] = [extra for extra in dataset_dict.get('extras') or []
                                  if extra.get('key') != 'ndp_creator_md5']
        if existing_md5:
            dataset_dict['extras'].append({'key': 'ndp_creator_md5', 'value': existing_md5})

        # Resources come from the Endpoint's catalog, so their ids mean nothing here
        for resource in dataset_dict.get('resources') or []:
            resource.pop('id', None)
            resource.pop('package_id', None)

        process_private_setting(dataset_dict, None)

        token = create_api_token(ep_user.name)
        try:
            response = requests.post(f'{ckan_url}/api/3/action/package_update',
                                     data=json.dumps(dataset_dict),
                                     headers={'Authorization': token,
                                              'Content-Type': 'application/json'})
        finally:
            delete_api_token(token)
        if response.status_code != 200:
            raise ValueError(f'Failed to update dataset: {response.text}')
        updated_dataset = response.json()['result']

        # Same group sharing as update_my_approved_package
        old_groups = get_allowed_groups(package) if package.get('private') else []
        new_groups = get_allowed_groups(dataset_dict) if dataset_dict.get('private') else []
        delete_dataset_from_groups(list(set(old_groups) - set(new_groups)), package['id'])
        save_dataset_to_groups(list(set(new_groups) - set(old_groups)), package['id'])

        index_approved_dataset(updated_dataset['id'], api_key)
        logger.info(f"Endpoint {ep_user.name} updated approved dataset {package['id']}")
        return updated_dataset
    except Exception as e:
        traceback.print_exc()
        return f'Error: {str(e)}', 400


def ep_delete_approved_package():
    """
    Delete one of the Endpoint's approved datasets from production (a soft delete).

    Body: {"id": "<production id>"}.
    """
    if request.method != 'POST':
        return "Method not allowed", 405
    try:
        ep_user = get_endpoint_service_user()
        dataset_dict = request.get_json(silent=True) or {}
        if not dataset_dict.get('id'):
            return 'Error: Missing required field: id', 400
        package = get_endpoint_remote_package(ep_user, dataset_dict['id'])
    except PermissionError as e:
        return f'Error: {e}', 403
    except LookupError as e:
        return f'Error: {e}', 404

    try:
        token = create_api_token(ep_user.name)
        try:
            response = requests.post(f'{ckan_url}/api/3/action/package_delete',
                                     data=json.dumps({'id': package['id']}),
                                     headers={'Authorization': token,
                                              'Content-Type': 'application/json'})
        finally:
            delete_api_token(token)
        if response.status_code != 200:
            raise ValueError(f'Failed to delete dataset: {response.text}')

        if package.get('private'):
            delete_dataset_from_groups(get_allowed_groups(package), package['id'])

        index_approved_dataset(package['id'], api_key)
        logger.info(f"Endpoint {ep_user.name} deleted approved dataset {package['id']}")
        return {'id': package['id'], 'state': 'deleted'}
    except Exception as e:
        traceback.print_exc()
        return f'Error: {str(e)}', 400

# ==== End Endpoint access to its approved datasets ====


def get_api_token():
    if request.method == 'POST' or request.method == 'GET':
        # Get the ID parameter from the request
        email = toolkit.request.args.get('email')
        if not email:
            return f'Error: Missing required parameter: email', 401
        logger.info(f"Got get_api_token request: {email}")

        try:
            user = get_or_create_user()
            logger.info(f"invoker: {user.fullname}  {user.email}")
            if not user.sysadmin and not is_admin() and not user.email == 'kaiucsd@gmail.com':
                return "Not authorized", 401

            user = model.User.by_email(email)
            if not user:
                # Create a new user
                username = email.replace('.', '_').replace('@', '_')
                user = model.User(name=username, email=email)
                user.fullname = username
                user.password = generate_random_password()
                user.state = model.State.ACTIVE
                model.Session.add(user)
                model.Session.commit()
                logger.info("user created")

            token_dict = {
                'name': f'{user.name}_{int(datetime.now().timestamp())}',
                'user': user.name
            }

            context = {'model': model, 'session': model.Session, 'user': 'ckan_admin'}
            result = logic.get_action('api_token_create')(context, token_dict)
            result['name'] = token_dict['name']
            return result  # Returns the created token details
                                
        except Exception as e:
            traceback.print_exc()
            return f'Error: {str(e)}', 400

        return email
    else:
        return "Method not allowed", 405

    
def get_ckan_id():
    if request.method == 'GET':
        try:
            # Get CKAN username
            username, email, roles, id = get_username_from_keycloak_token()
            logger.info(f"Got CKAN username and email: {username}, {email}")

            user = get_remote_user(username)
            if user:
                logger.info(f"Found ckan user id: {user['id']}")
                return user['id']
            else:
                return f'Error: not a CKAN user', 400
        except Exception as e:
            traceback.print_exc()
            return f'Error: {str(e)}', 400
    else:
        return "Method not allowed", 405


from urllib.parse import urlencode


def build_visibility_filter(user_project_ids, user_id):
    
    filters = ['(private:false)']
    if user_id:
        filters.append(f'(private:true AND creator_user_id:"{user_id}")')
    
    if user_project_ids:
        # Build exact match conditions for each project ID
        exact_matches = []
        for project_id in user_project_ids:
            # Match the exact JSON format: ["<project_id>"]
            exact_matches.append(f'extras_existingGroupIds:"{project_id}"')
        
        # Combine with OR
        group_filter = " OR ".join(exact_matches)
        # Add to filters with private requirement
        filters.append(f"(private:true AND ({group_filter}))")
    
    return ' OR '.join(filters)


def search_package():
    if request.method == 'POST' or request.method == 'GET':
        try:
            # Get request data
            if request.method == 'POST':
                data_dict = request.get_json(silent=True) or {}
            else:
                data_dict = dict(request.args)
            logger.warning(f"search package: {data_dict}")
                
            username, email, roles, user_id = get_username_from_keycloak_token()
            logger.warning(f"Got the user info: {username} {email} {user_id}")

            try:
                user = get_remote_user(username)
                user_id = user['id']
                logger.warning(f"Found ckan user id: {user['id']}")
            except:
                user_id = None

            group_ids = get_user_keycloak_groups(user_id)
            logger.warning(f"Got the user group: {group_ids}")
            
            visibility_filter = build_visibility_filter(group_ids, user_id)
            logger.warning(f"visibility filter: {visibility_filter}")

            original_fq = data_dict.get('fq', '')
            modified_data_dict = data_dict.copy()
    
            if original_fq:
                modified_data_dict['fq'] = f'(({original_fq}) AND ({visibility_filter}))'
            else:
                modified_data_dict['fq'] = f'({visibility_filter})'
    
            modified_data_dict['include_private'] = True
            logger.warning(f"modified_data_dict: {json.dumps(modified_data_dict, indent=4)}")
            
            package_search_url = f'{ckan_url}/api/3/action/package_search'
            logger.warning(f"API request URL: {package_search_url}?{urlencode(modified_data_dict)}")

            response = requests.get(package_search_url,
                                    headers=headers,
                                    params=modified_data_dict)
        
            if response.status_code == 200:
                packages = response.json()['result']
                return json.dumps(packages, indent=4)
            else:
                return response.text, 400
                    
        except Exception as e:
            traceback.print_exc()
            logger.error(f"Error in search_package: {str(e)}")
            return f'Error: {str(e)}', 400        

    else:
        return "Method not allowed", 405


# ------------------------------------------------------


def get_user_api_tokens(user_id_or_name):
    """Get API tokens with minimal context"""
    
    context = {'ignore_auth': True}
    data_dict = {'user': user_id_or_name}
    
    try:
        tokens = toolkit.get_action('api_token_list')(context, data_dict)
        return tokens
    except Exception as e:
        logger.info(f"Error: {e}")
        return None


POP_ENDPOINT_USER_ABOUT_PREFIX = 'Service user for POP endpoint organization '


def is_organization_admin(user, organization):
    """True if the user is an active admin member of the organization."""
    member = model.Session.query(model.Member).filter(
        model.Member.group_id == organization.id,
        model.Member.table_id == user.id,
        model.Member.table_name == 'user',
        model.Member.state == 'active',
        model.Member.capacity == 'admin'
    ).first()
    return member is not None


def get_or_create_endpoint_user(organization):
    """
    Get or create the service user for a POP endpoint organization.

    The service user has the same name as the organization (ep-<config-id>),
    no email and a random password nobody knows; it is never used to log in.
    Its only membership is editor of that one organization, so an API token
    issued for it can write to that organization only.
    """
    about = f'{POP_ENDPOINT_USER_ABOUT_PREFIX}{organization.name}'
    ep_user = model.User.get(organization.name)
    if ep_user is None:
        ep_user = model.User(name=organization.name)
        ep_user.fullname = f'POP endpoint {organization.name}'
        ep_user.about = about
        ep_user.password = generate_random_password()
        ep_user.state = model.State.ACTIVE
        model.Session.add(ep_user)
        model.Session.commit()
        logger.info(f"Created POP endpoint service user: {ep_user.name}")
    elif ep_user.about != about or ep_user.sysadmin:
        # A user with this name exists but isn't our service user
        raise ValueError(f'User {organization.name} is not a POP endpoint service user')

    member = model.Session.query(model.Member).filter(
        model.Member.group_id == organization.id,
        model.Member.table_id == ep_user.id,
        model.Member.table_name == 'user'
    ).first()
    if member is None:
        member = model.Member(group=organization, table_id=ep_user.id,
                              table_name='user', capacity='editor')
        model.Session.add(member)
        model.Session.commit()
    elif member.capacity != 'editor' or member.state != 'active':
        member.capacity = 'editor'
        member.state = 'active'
        model.Session.commit()

    return ep_user


def get_pop_prekan_token():
    if request.method == 'POST' or request.method == 'GET':
        try:
            # Check for secret token in custom header (e.g., 'X-Secret-Token')
            secret_token = request.headers.get('X-Secret-Token')

            # Check the secret token occurence
            if not secret_token:
                return "Missing X-Secret-Token header", 401

            # Validate the secret token
            if secret_token != POP_SECRET_TOKEN:
                return "Invalid X-Secret-Token", 403
            logger.warning(f"Got the secret token")
            
            # Get or create the user from the keycloak token
            user = get_or_create_user()

            # Get the org parameter from the request   
            org_name = toolkit.request.args.get('org')
            if not org_name:
                return f'Error: Missing required parameter: org', 401
            logger.warning(f"Got get_pop_api_token request: {org_name}")
                
            organization = model.Group.get(munge_title_to_name(org_name))
            if not organization:
                logger.warning(f"create organization: {org_name}")
                organization = process_user_and_organization(user, org_name, capacity='admin')
            elif organization.description != 'Created by POP':
                logger.warning(f"organization.description: {organization.description}")
                return f'Error: Invalid organization {org_name}', 401
            elif not is_organization_admin(user, organization):
                # Only an admin of an existing endpoint organization (its owner)
                # may get a key for it
                logger.warning(f"{user.name} is not an admin of {organization.name}")
                return f'Error: Invalid request', 401

            # Issue the key for the endpoint's own service user (editor of this
            # organization only), not for the calling user, so the key can't
            # write to the owner's other organizations
            ep_user = get_or_create_endpoint_user(organization)

            token_dict = {
                'name': f'pop__{org_name}__{ep_user.name}__{int(datetime.now().timestamp())}',
                'user': ep_user.name
            }

            context = {'model': model, 'session': model.Session, 'user': 'ckan_admin'}
            result = logic.get_action('api_token_create')(context, token_dict)
            result['name'] = token_dict['name']
            return result  # Returns the created token details
            
        except Exception as e:
            traceback.print_exc()
            logger.error(f"Error in get_pop_api_token: {str(e)}")
            return f'Error: {str(e)}', 400
    else:
        return "Method not allowed", 405
