"""
Outbound notification helpers for the alarms package.

Centralizes every way an alarm reaches the outside world: Icinga heartbeats,
email/SMS alerts (with attachments), and Mattermost posts (including
per-volcano and ad-hoc channel fan-out). Also provides the formatting helpers
that turn raw alarm data into human-readable subjects, bodies, timestamp
strings, and nearest-volcano summaries.

Recipient lists are resolved from the distribution and phonebook YAML files,
and server endpoints/credentials are read from environment variables (SMTP,
Mattermost, and Icinga settings).
"""

import json
import os
import re
import smtplib
import ssl
import time
import warnings
from email import encoders
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

import requests
import urllib3
import yaml
from pandas import Timestamp

from volc_alarms.utils.setup_utils import get_logger

logger = get_logger(__name__)

warnings.filterwarnings("ignore")

def icinga(config, state, state_message, send=True):
    """Send alarm state and message to Icinga monitoring system.

    Requires environment variables for Icinga configuration:
    - ICINGA_URL
    - ICINGA_USERNAME
    - ICINGA_PASSWORD
    - ICINGA_HOST_NAME

    Parameters
    ----------
    config : object
        Configuration object containing alarm settings and optional icinga_service_name
    state : str
        The state to report (OK, WARNING, CRITICAL, or UNKNOWN)
    state_message : str
        The message describing the current state
    send : bool, optional
        Whether to actually send the message to Icinga2, by default True

    Returns
    -------
    None
    """

    if not send:
        logger.info("Not attempting to send heartbeat to icinga.")
        return

    logger.info("Sending state and message to icinga:")
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    states = {"OK": 0, "WARNING": 1, "CRITICAL": 2, "UNKNOWN": 3}

    state_num = states[state]

    #### which icinga service ####
    ##############################
    if hasattr(config, "icinga_service_name"):
        icinga_service_name = config.icinga_service_name
    else:
        icinga_service_name = config.alarm_name
    ##############################
    ##############################

    headers = {"Accept": "application/json", "X-HTTP-Method-Override": "POST"}
    data = {
        "type": "Service",
        "filter": 'host.name=="{}" && service.name=="{}"'.format(
            os.environ["ICINGA_HOST_NAME"], icinga_service_name
        ),
        "exit_status": state_num,
        "plugin_output": state_message,
    }

    try:
        resp = requests.get(
            os.environ["ICINGA_URL"],
            headers=headers,
            auth=(os.environ["ICINGA_USERNAME"], os.environ["ICINGA_PASSWORD"]),
            data=json.dumps(data),
            # verify=False is intentional: the internal icinga host uses a
            # self-signed "Icinga CA" cert that is not in any available CA
            # bundle (and its CN does not match the connect hostname). All other
            # outbound requests in this package verify certificates.
            verify=False,
            timeout=10,
        )
        if resp.status_code == 200:
            logger.info(resp.json()["results"][0]["status"])
            logger.info("Success. Message sent to icinga2")
        else:
            logger.info(f"Status code = {resp.status_code:g}")
            logger.error("Failed to send message to icinga2")
    except (requests.exceptions.RequestException, RuntimeError) as e:
        logger.error("requests error. Failed to send message to icinga")
        logger.error(f"An unexpected error occurred: {e}")

    return


def attachments_tolist(attachment):
    """Convert attachment path(s) to a list format.

    Parameters
    ----------
    attachment : str, list, or None
        A single file path, list of file paths, or None

    Returns
    -------
    list
        A list of attachment file paths. Returns empty list if None provided.
    """
    if not attachment:
        attachment = []
    else:
        if not isinstance(attachment, list):
            attachment = [attachment]
    return attachment


def get_recipients_list(alarm_name, test=False):
    """Retrieve recipient email addresses for a given alarm from distribution list.
    
    Requires the following environment variables:
    - DISTRIBUTION_FILE: path to distribution list YAML file
    - PHONEBOOK_FILE: path to phonebook YAML file

    Parameters
    ----------
    alarm_name : str
        Name of the alarm to look up recipients for
    test : bool, optional
        If True, returns error recipients for testing purposes, by default False

    Returns
    -------
    list
        List of recipient email addresses from distribution.yml and phonebook.yml
    """

    # read & parse notification list
    dist_file = Path(os.environ["DISTRIBUTION_FILE"])
    with open(dist_file, "r") as file:
        distribution = yaml.safe_load(file)

    # read & parse phonebook
    phonebook_file = Path(os.environ["PHONEBOOK_FILE"])
    with open(phonebook_file, "r") as file:
        users = yaml.safe_load(file) 

    alarm_key = alarm_name
    if test:
        if "Test" in distribution:
            alarm_key = "Test"
            logger.info("Test mode. Sending message to 'Test' recipients")
        else:
            alarm_key = "Error"
            logger.info("Test mode. No 'Test' group found; sending message to 'Error' recipients")
    else:
        if alarm_name not in distribution:
            alarm_key = "All Alarms"
            logger.info("Defaulting to 'All alarms' list")
        else:
            logger.info(f"Sending to '{alarm_name}' recipients")

    recipients = []
    for user in distribution[alarm_key]:
        if user not in users:
            logger.error(f"\nERROR!! {user} not in phonebook! No message sent to {user}")
            continue
        recipients.append(users[user])
        logger.info(f"{user}: {users[user]}")      

    if not recipients:
        logger.warning(f"No recipient found. Check distribution list for {alarm_name}")

    return recipients


def send_alert(alarm_name, subject, body, attachment=None, test=False):
    """Send alarm alert via email with optional attachments.

    Parameters
    ----------
    alarm_name : str
        Name of the alarm to include in the from address
    subject : str
        Email subject line
    body : str
        Email body content
    attachment : str, list, or None, optional
        File path(s) to attach to the email, by default None
    test : bool, optional
        If True, sends to error recipients list, by default False

    Returns
    -------
    None
    """

    logger.info("Sending alarm email and sms...")

    recipients = get_recipients_list(alarm_name, test=test)
    fromaddr = alarm_name.replace(" ", "_") + "@usgs.gov"

    if test:
        subject = f"TEST: {subject}"

    msg = MIMEMultipart()
    msg["From"] = fromaddr
    msg["Subject"] = subject
    msg["To"] = ", ".join(recipients)
    msg.attach(MIMEText(body, "plain"))

    attachment_list = attachments_tolist(attachment)
    for file in attachment_list:
        with open(file, "rb") as attachment_file:
            part = MIMEBase("image", "jpeg")
            part.set_payload(attachment_file.read())
            encoders.encode_base64(part)
            part.add_header("Content-Disposition", f"attachment; filename={file.name}")
            msg.attach(part)

    host = os.environ["SMTP_IP"]
    port = int(os.environ["SMTP_PORT"])
    security = os.environ.get("SMTP_SECURITY", "ssl").strip().lower()

    if security == "starttls":
        server = smtplib.SMTP(host=host, port=port)
        server.starttls(context=ssl.create_default_context())
    else:
        server = smtplib.SMTP_SSL(host=host, port=port)

    text = msg.as_string()
    server.sendmail(fromaddr, recipients, text)
    server.quit()


def connect_mattermost():
    """Establish and authenticate connection to Mattermost server.

    Every request uses a (connect, read) timeout, and login is attempted several
    times (sleeping 2 s, then 4 s, ... between attempts). If every attempt fails
    the last exception is re-raised. Without a timeout, mattermostdriver lets an
    unreachable server hang for ~2 minutes.

    Uses environment variables:
    - MATTERMOST_SERVER_URL
    - MATTERMOST_USER_ID
    - MATTERMOST_USER_PASS
    - MATTERMOST_CONNECT_TIMEOUT: seconds to wait to connect
    - MATTERMOST_READ_TIMEOUT: seconds to wait for a response
    - MATTERMOST_LOGIN_ATTEMPTS: login attempts before giving up (minimum 1)
    - REQUESTS_CA_BUNDLE (optional): path to a CA bundle for TLS verification.
      Falls back to the default trust store (certifi) if unset. This is the
      standard variable honored by the ``requests`` library that
      ``mattermostdriver`` uses internally.

    The three ``MATTERMOST_*`` timeout/attempt variables have defaults (5, 30 and
    3) applied by ``setup_utils.load_environment``; override them in ``.env``.

    Returns
    -------
    mattermostdriver.Driver
        Authenticated Mattermost driver instance
    """
    from mattermostdriver import Driver

    connect_timeout = float(os.environ["MATTERMOST_CONNECT_TIMEOUT"])
    read_timeout = float(os.environ["MATTERMOST_READ_TIMEOUT"])
    login_attempts = max(1, int(os.environ["MATTERMOST_LOGIN_ATTEMPTS"]))
    
    mm = Driver(
        {
            "url": os.environ["MATTERMOST_SERVER_URL"],
            "login_id": os.environ["MATTERMOST_USER_ID"],
            "password": os.environ["MATTERMOST_USER_PASS"],
            "scheme": "https",
            "port": 443,
            "verify": os.environ.get("REQUESTS_CA_BUNDLE") or True,
            "request_timeout": (connect_timeout, read_timeout),
        }
    )

    for attempt in range(1, login_attempts + 1):
        try:
            mm.login()
            break
        except requests.exceptions.RequestException as e:
            if attempt == login_attempts:
                raise
            logger.warning(
                f"Mattermost login failed (attempt {attempt}/{login_attempts}): {e}"
            )
            time.sleep(2 * attempt)

    return mm


def format_mm_message(subject, body, config):
    """Format alarm message for Mattermost post with markdown formatting.

    Parameters
    ----------
    subject : str
        Message subject/title
    body : str
        Message body content with alarm data
    config : object
        Configuration object containing alarm_name

    Returns
    -------
    str
        Formatted message with Mattermost markdown syntax
    """
    p = re.compile(r"\n(.*)\*(:.*)", re.MULTILINE)
    body = p.sub(r"\n- [x] **\1**\2", body)
    p = re.compile(r"\n([A-Z,1-9]{3,4}:.*/.*)", re.MULTILINE)
    body = p.sub(r"\n- [ ] \1", body)

    body = body.replace("Start: ", "Start:  ")
    body = body.replace("End: ", "End:    ")

    if config.alarm_name != "PIREP":
        subject = subject.replace("--- ", "")
        subject = subject.replace(" ---", "")
        message = f"### **{subject}**\n\n{body}"
    else:
        if "URGENT" in subject:
            message = f"### **{subject}**\n\n{body}"
        else:
            message = f"#### **{subject}**\n\n{body}"

    return message


def upload_mm_attachments(mm, channel_id, attachment):
    """Upload attachment files to a Mattermost channel.

    Parameters
    ----------
    mm : mattermostdriver.Driver
        Authenticated Mattermost driver instance
    channel_id : str
        ID of the target Mattermost channel
    attachment : str, list, or None
        File path(s) to upload

    Returns
    -------
    list
        List of uploaded file IDs from Mattermost
    """
    upload_files = attachments_tolist(attachment)

    ## Upload attachment(s)
    file_ids = []
    for file in upload_files:
        with open(file, 'rb') as f:
            file_info = mm.files.upload_file(
                channel_id=channel_id,
                files={'files': (file.name, f)}
            )['file_infos'][0]
            file_ids.append(file_info['id'])

    return file_ids


def post_mattermost(
    config,
    subject,
    body,
    attachment=None,
    send=False,
    test=False,
    volcano=None,
    channel_ids=None,
):
    """Post alarm message to Mattermost channel with optional attachments.
    
    Requires environment variables for Mattermost configuration:
    - MATTERMOST_DEFAULT_CHANNEL_ID
    - MATTERMOST_POST_URL
    - MATTERMOST_TEST_CHANNEL_ID (optional)

    Parameters
    ----------
    config : object
        Configuration object containing alarm_name and optional mattermost_channel_id
    subject : str
        Message subject/title
    body : str
        Message body content
    attachment : str, list, or None, optional
        File path(s) to attach to the post, by default None
    send : bool, optional
        Whether to actually post to Mattermost, by default False
    test : bool, optional
        If True, posts to test channel and prefixes subject with "TEST:", by default False
    volcano : str, optional
        If provided and present in ``config.mm_response_channels``, also posts to
        that volcano's response channel, by default None
    channel_ids : list, optional
        Additional Mattermost channel ids to post the same message to (e.g. for
        thermal or elevated-volcano routing). Skipped in test mode. By default None.

    Returns
    -------
    str
        URL of the posted message, or empty string if send=False
    """

    if not send:
        logger.info("Not posting anything to Mattermost")
        return ""

    logger.info("Posting to mattermost...")

    channel_id = os.environ["MATTERMOST_DEFAULT_CHANNEL_ID"]
    if hasattr(config, "mattermost_channel_id"):
        channel_id = config.mattermost_channel_id      

    if test:
        channel_id = os.environ["MATTERMOST_TEST_CHANNEL_ID"]
        subject = f"TEST: {subject}"

    mm = connect_mattermost()
    file_ids = upload_mm_attachments(mm, channel_id, attachment)
    message = format_mm_message(subject, body, config)

    message_details = {
        "channel_id": channel_id,
        "message": message,
        "file_ids": file_ids
    }

    try:
        post = mm.posts.create_post(options=message_details)
    except (requests.exceptions.RequestException, RuntimeError) as e:
        logger.error("Error posting to Mattermost. Retrying once...")
        logger.error(f"An unexpected error occurred: {e}")
        time.sleep(2)
        post = mm.posts.create_post(options=message_details)

    url = f"mattermost://{os.environ['MATTERMOST_POST_URL']}/{post['id']}"
    
    if not test and volcano is not None:  # noqa: SIM102
        if volcano in getattr(config, "mm_response_channels", "empty"):
            logger.info(f"Posting to {volcano} Mattermost response channel")
            volcano_channel_id = config.mm_response_channels[volcano]
            volcano_file_ids = upload_mm_attachments(mm, volcano_channel_id, attachment)
            message_details = {
                "channel_id": volcano_channel_id,
                "message": message,
                "file_ids": volcano_file_ids,
            }
            post = mm.posts.create_post(options=message_details)

    # Post the same message to any additional routing channels (skip in test).
    if not test and channel_ids:
        for extra_id in channel_ids:
            logger.info(f"Posting to additional Mattermost channel {extra_id}")
            extra_file_ids = upload_mm_attachments(mm, extra_id, attachment)
            mm.posts.create_post(
                options={
                    "channel_id": extra_id,
                    "message": message,
                    "file_ids": extra_file_ids,
                }
            )

    return url


def format_timestring(t1, t2=None):
    """Format a UTC time (or time range) with its local-timezone equivalent.

    Chooses second- or minute-level precision automatically based on whether
    the inputs carry sub-minute information. The local timezone is read from
    the ``TIMEZONE`` environment variable.

    Parameters
    ----------
    t1 : obspy.UTCDateTime
        The time, or the start of the range.
    t2 : obspy.UTCDateTime, optional
        End of the range. If omitted, only ``t1`` is formatted.

    Returns
    -------
    str
        A multi-line string showing the time(s) in both UTC and local time.
    """
    if t2 is not None and (t2 - t1) % 60 != 0:
        str_fmt = "%Y-%m-%d %H:%M:%S"
    elif (t2 is not None) and (t1.second !=0 or t2.second !=0):
        str_fmt = "%Y-%m-%d %H:%M:%S"
    elif t1.second !=0:
        str_fmt = "%Y-%m-%d %H:%M:%S"
    else:
        str_fmt = "%Y-%m-%d %H:%M"

    t1_str = t1.strftime(str_fmt)
    t1_local = Timestamp(t1.datetime, tz="UTC")
    t1_local = t1_local.tz_convert(os.environ["TIMEZONE"])
    t1_local_str = t1_local.strftime(str_fmt)

    if t2 is not None:    
        t2_str = t2.strftime(str_fmt)
        t2_local = Timestamp(t2.datetime, tz="UTC")
        t2_local = t2_local.tz_convert(os.environ["TIMEZONE"])
        t2_local_str = t2_local.strftime(str_fmt)

        time_str = f"Start: {t1_str} (UTC)\nEnd: {t2_str} (UTC)\n\n"
        time_str = f"{time_str}Start: {t1_local_str} ({t1_local.tzname()})"
        time_str = f"{time_str}\nEnd: {t2_local_str} ({t2_local.tzname()})"
    else:
        time_str = f"{t1_str} UTC\n{t1_local_str} {t1_local.tzname()}"

    return time_str


def format_nearest_volcanoes(volcs, n=3):
    """Format the ``n`` nearest volcanoes as a human-readable string.

    Parameters
    ----------
    volcs : pandas.DataFrame
        Volcano table with ``Name`` and ``distance`` columns, as produced by
        :func:`processing.volcano_distance`. Rows are sorted by ascending
        distance before selection.
    n : int, optional
        Number of nearest volcanoes to include (default 3).

    Returns
    -------
    str
        Comma-separated ``"Name (dist km)"`` entries, e.g.
        ``"Spurr (12 km), Redoubt (48 km)"``. Underscores in names are
        replaced with spaces. Returns an empty string if ``volcs`` is empty.
    """
    nearest = volcs.sort_values("distance").head(n)
    parts = [f"{row.Name} ({row.distance:.0f} km)" for _, row in nearest.iterrows()]
    return ", ".join(parts).replace("_", " ")
