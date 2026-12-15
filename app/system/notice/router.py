"""通知公告"""

from datetime import datetime

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.schemas import SysUserDetails
from app.database import get_db
from app.dependencies import get_current_user, require_perm
from app.exceptions import BusinessException
from app.pagination import PageResult
from app.response import Result, ResultCode
from app.serializers import BigId
from app.system.log.constants import ActionTypeEnum, LogModuleEnum
from app.system.log.operation_log import operation_log
from app.system.notice.models import SysNotice, SysUserNotice
from app.system.user.models import SysUser
from app.tool.realtime.manager import broadcast, get_online_users, send_to_user
from app.tool.realtime.topics import NOTICE_CHANGED, TOPIC_NOTICE
from app.utils import parse_date_range

router = APIRouter(prefix="/api/v1/notices", tags=["通知公告"])


class NoticeQuery(BaseModel):
    pageNum: int = Field(default=1, ge=1)
    pageSize: int = Field(default=10, ge=1, le=100)
    title: str | None = None
    publishStatus: int | None = None
    publishTime: list[str] | None = None
    userId: int | None = None
    isRead: int | None = None


class NoticeForm(BaseModel):
    id: BigId | None = None
    title: str = Field(..., max_length=50)
    content: str = Field(...)
    type: int
    level: str = Field(max_length=5)
    targetType: int = Field(...)
    targetUserIds: list | str | None = Field(default=None)


class NoticeVO(BaseModel):
    id: BigId | None = None
    title: str = ""
    content: str = ""
    type: int = 1
    level: str | None = None
    targetType: int | None = Field(default=None, validation_alias="target_type")
    targetUserIds: str | None = Field(default=None, validation_alias="target_user_ids")
    publisherId: int | None = Field(default=None, validation_alias="publisher_id")
    publishStatus: int = Field(default=0, validation_alias="publish_status")
    publishTime: datetime | None = Field(default=None, validation_alias="publish_time")
    revokeTime: datetime | None = Field(default=None, validation_alias="revoke_time")
    createTime: datetime | None = Field(default=None, validation_alias="create_time")
    updateTime: datetime | None = Field(default=None, validation_alias="update_time")
    model_config = {"from_attributes": True}


class NoticeDetailVO(NoticeVO):
    publisherName: str | None = None


class UserNoticeVO(BaseModel):
    id: BigId | None = None
    title: str = ""
    content: str = ""
    type: int = 1
    level: str | None = None
    publisherName: str | None = None
    publishTime: str | None = None
    isRead: int = 0
    readTime: str | None = None
    createTime: str | None = None
    model_config = {"from_attributes": True}


class NoticeService:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def get_page(self, query: NoticeQuery) -> PageResult:
        conditions = [SysNotice.is_deleted == 0]
        if query.title:
            conditions.append(SysNotice.title.ilike(f"%{query.title}%"))
        if query.publishStatus is not None:
            conditions.append(SysNotice.publish_status == query.publishStatus)
        start_time, end_time = parse_date_range(query.publishTime)
        if start_time is not None:
            conditions.append(SysNotice.publish_time >= start_time)
        if end_time is not None:
            conditions.append(SysNotice.publish_time <= end_time)

        base = select(SysNotice).where(*conditions)
        total = (await self.db.execute(select(func.count()).select_from(base.subquery()))).scalar() or 0
        offset = (query.pageNum - 1) * query.pageSize
        rows = await self.db.execute(
            select(SysNotice)
            .where(*conditions)
            .order_by(SysNotice.publish_time.desc(), SysNotice.create_time.desc())
            .offset(offset)
            .limit(query.pageSize)
        )
        vo_list = [NoticeVO.model_validate(r, from_attributes=True) for r in rows.scalars().all()]
        return PageResult(records=vo_list, total=total, pageNum=query.pageNum, pageSize=query.pageSize)

    async def get_by_id(self, notice_id: int, user_id: int | None = None) -> NoticeVO:
        """通知详情，登录用户查看时同步标记为已读"""
        obj = await self.db.get(SysNotice, notice_id)
        if obj is None:
            raise BusinessException(code=ResultCode.DATA_NOT_FOUND, msg="通知不存在")
        if user_id is not None:
            await self.db.execute(
                update(SysUserNotice)
                .where(
                    SysUserNotice.notice_id == notice_id,
                    SysUserNotice.user_id == user_id,
                    SysUserNotice.is_read == 0,
                )
                .values(is_read=1, read_time=datetime.now())
            )
        return NoticeVO.model_validate(obj, from_attributes=True)

    async def get_preview(self, notice_id: int) -> NoticeDetailVO:
        """管理端预览通知，不修改阅读状态"""
        stmt = select(SysNotice).where(SysNotice.id == notice_id, SysNotice.is_deleted == 0)
        notice = (await self.db.execute(stmt)).scalar_one_or_none()
        if notice is None:
            raise BusinessException(code=ResultCode.DATA_NOT_FOUND, msg="通知不存在")
        detail = NoticeDetailVO.model_validate(notice, from_attributes=True)
        if notice.publisher_id is not None:
            publisher = await self.db.get(SysUser, notice.publisher_id)
            detail.publisherName = (publisher.nickname or publisher.username) if publisher else None
        return detail

    @staticmethod
    def _join_target_user_ids(target_user_ids: list | str | None) -> str | None:
        """把目标用户 ID 列表或字符串转为逗号分隔字符串"""
        if isinstance(target_user_ids, list):
            return ",".join(str(item) for item in target_user_ids)
        if target_user_ids is not None:
            return str(target_user_ids)
        return None

    async def create(self, form: NoticeForm, create_by: int) -> NoticeVO:
        if form.targetType == 2 and not form.targetUserIds:
            raise BusinessException(code=ResultCode.PARAM_VALID_FAIL, msg="推送指定用户不能为空")
        obj = SysNotice(
            title=form.title,
            content=form.content,
            type=form.type,
            level=form.level,
            target_type=form.targetType,
            target_user_ids=self._join_target_user_ids(form.targetUserIds),
            publish_status=0,
            create_by=create_by,
        )
        self.db.add(obj)
        await self.db.flush()
        return NoticeVO.model_validate(obj, from_attributes=True)

    async def update(self, notice_id: int, form: NoticeForm, update_by: int) -> NoticeVO:
        obj = await self.db.get(SysNotice, notice_id)
        if obj is None:
            raise BusinessException(code=ResultCode.DATA_NOT_FOUND, msg="通知不存在")
        if form.targetType == 2 and not form.targetUserIds:
            raise BusinessException(code=ResultCode.PARAM_VALID_FAIL, msg="推送指定用户不能为空")
        obj.title = form.title
        obj.content = form.content
        obj.type = form.type
        obj.level = form.level
        obj.target_type = form.targetType
        obj.target_user_ids = self._join_target_user_ids(form.targetUserIds)
        obj.update_by = update_by
        await self.db.flush()
        return NoticeVO.model_validate(obj, from_attributes=True)

    async def get_notice_form(self, notice_id: int) -> NoticeForm:
        obj = await self.db.get(SysNotice, notice_id)
        if obj is None:
            raise BusinessException(code=ResultCode.DATA_NOT_FOUND, msg="通知不存在")
        return NoticeForm.model_validate(obj, from_attributes=True)

    async def publish(self, notice_id: int, publisher_id: int) -> tuple[dict, list[tuple[int, str]]]:
        """发布通知：写未读记录，返回推送用的通知体与目标用户(id,username)列表"""
        obj = await self.db.get(SysNotice, notice_id)
        if obj is None:
            raise BusinessException(code=ResultCode.DATA_NOT_FOUND, msg="通知不存在")
        if obj.publish_status == 1:
            raise BusinessException(code=ResultCode.SYSTEM_ERROR, msg="通知已发布")

        # 删除旧未读记录（支持重新发布）
        await self.db.execute(delete(SysUserNotice).where(SysUserNotice.notice_id == notice_id))

        # 按目标类型筛选用户
        if obj.target_type == 2:
            ids = [int(x) for x in (obj.target_user_ids or "").split(",") if x.strip()]
            rows = await self.db.execute(
                select(SysUser.id, SysUser.username).where(SysUser.id.in_(ids), SysUser.is_deleted == 0)
            )
        else:
            rows = await self.db.execute(
                select(SysUser.id, SysUser.username).where(SysUser.status == 1, SysUser.is_deleted == 0)
            )
        target_users: list[tuple[int, str]] = [(uid, uname) for uid, uname in rows.all()]

        # 批量写入未读记录
        if target_users:
            self.db.add_all([SysUserNotice(notice_id=notice_id, user_id=uid, is_read=0) for uid, _ in target_users])

        obj.publish_status = 1
        obj.publish_time = datetime.now()
        obj.publisher_id = publisher_id
        await self.db.flush()

        notice_vo = {
            "id": obj.id,
            "title": obj.title,
            "type": obj.type,
            "publishTime": obj.publish_time.isoformat() if obj.publish_time else None,
        }
        return notice_vo, target_users

    async def revoke(self, notice_id: int) -> int:
        """撤回通知：置撤回状态、删除未读记录，返回通知 ID"""
        obj = await self.db.get(SysNotice, notice_id)
        if obj is None:
            raise BusinessException(code=ResultCode.DATA_NOT_FOUND, msg="通知不存在")
        if obj.publish_status != 1:
            raise BusinessException(code=ResultCode.SYSTEM_ERROR, msg="通知未发布或已撤回")
        obj.publish_status = -1
        obj.revoke_time = datetime.now()
        await self.db.execute(delete(SysUserNotice).where(SysUserNotice.notice_id == notice_id))
        await self.db.flush()
        return notice_id

    async def read_all(self, user_id: int) -> None:
        rows = await self.db.execute(
            select(SysUserNotice.id).where(SysUserNotice.user_id == user_id, SysUserNotice.is_read == 0)
        )
        for (nid,) in rows:
            obj = await self.db.get(SysUserNotice, nid)
            if obj:
                obj.is_read = 1
                obj.read_time = datetime.now()
        await self.db.flush()

    async def get_my_page(self, query: NoticeQuery, user_id: int) -> PageResult:
        """查询当前用户已发布的通知分页，支持标题与已读状态筛选"""
        conditions = [
            SysNotice.is_deleted == 0,
            SysNotice.publish_status == 1,
            SysUserNotice.user_id == user_id,
            SysUserNotice.is_deleted == 0,
        ]
        if query.title:
            conditions.append(SysNotice.title.ilike(f"%{query.title}%"))
        if query.isRead is not None:
            conditions.append(SysUserNotice.is_read == query.isRead)
        stmt = (
            select(SysNotice, SysUserNotice.is_read, SysUserNotice.read_time, SysUser.nickname)
            .join(SysUserNotice, SysUserNotice.notice_id == SysNotice.id)
            .join(SysUser, SysUser.id == SysNotice.publisher_id, isouter=True)
            .where(*conditions)
        )
        total = (await self.db.execute(select(func.count()).select_from(stmt.subquery()))).scalar() or 0
        offset = (query.pageNum - 1) * query.pageSize
        rows = await self.db.execute(
            stmt.order_by(SysNotice.publish_time.desc(), SysNotice.create_time.desc())
            .offset(offset)
            .limit(query.pageSize)
        )
        vo_list = []
        for notice, is_read, read_time, publisher_name in rows.all():
            vo_list.append(
                UserNoticeVO(
                    id=notice.id,
                    title=notice.title,
                    content=notice.content,
                    type=notice.type,
                    level=notice.level,
                    publisherName=publisher_name,
                    publishTime=str(notice.publish_time) if notice.publish_time else None,
                    isRead=is_read or 0,
                    readTime=str(read_time) if read_time else None,
                    createTime=str(notice.create_time) if notice.create_time else None,
                )
            )
        return PageResult(records=vo_list, total=total, pageNum=query.pageNum, pageSize=query.pageSize)

    async def delete(self, ids: str) -> int:
        """批量软删通知，返回实际删除条数"""
        id_list = [int(x) for x in str(ids or "").split(",") if x.strip().isdigit()]
        if not id_list:
            raise BusinessException(code=ResultCode.PARAM_VALID_FAIL, msg="删除的通知公告数据为空")
        stmt = update(SysNotice).where(SysNotice.id.in_(id_list), SysNotice.is_deleted == 0).values(is_deleted=1)
        return (await self.db.execute(stmt)).rowcount


@router.get("", summary="通知分页", dependencies=[Depends(require_perm("sys:notice:list"))])
async def get_notices(
    pageNum: int = Query(default=1, ge=1),
    pageSize: int = Query(default=10, ge=1, le=100),
    title: str | None = None,
    publishStatus: int | None = None,
    publishTime: list[str] | None = Query(default=None),
    userId: int | None = None,
    isRead: int | None = None,
    db: AsyncSession = Depends(get_db),
):
    q = NoticeQuery(
        pageNum=pageNum,
        pageSize=pageSize,
        title=title,
        publishStatus=publishStatus,
        publishTime=publishTime,
        userId=userId,
        isRead=isRead,
    )
    return Result(data=await NoticeService(db).get_page(q))


@router.get("/my", summary="我的通知")
async def get_my_notices(
    pageNum: int = Query(default=1, ge=1),
    pageSize: int = Query(default=10, ge=1, le=100),
    title: str | None = None,
    publishStatus: int | None = None,
    publishTime: list[str] | None = Query(default=None),
    userId: int | None = None,
    isRead: int | None = None,
    user: SysUserDetails = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    q = NoticeQuery(
        pageNum=pageNum,
        pageSize=pageSize,
        title=title,
        publishStatus=publishStatus,
        publishTime=publishTime,
        userId=userId,
        isRead=isRead,
    )
    return Result(data=await NoticeService(db).get_my_page(q, user.userId))


@router.get("/{notice_id}/preview", summary="管理端预览通知", dependencies=[Depends(require_perm("sys:notice:list"))])
async def get_notice_preview(
    notice_id: int,
    db: AsyncSession = Depends(get_db),
):
    return Result(data=await NoticeService(db).get_preview(notice_id))


@router.get("/{notice_id}/detail", summary="阅读获取通知详情")
async def get_notice_detail(
    notice_id: int,
    user: SysUserDetails = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return Result(data=await NoticeService(db).get_by_id(notice_id, user.userId))


@router.post("", summary="创建通知", dependencies=[Depends(require_perm("sys:notice:create"))])
@operation_log(module=LogModuleEnum.NOTICE, action_type=ActionTypeEnum.INSERT, title="新增通知")
async def create_notice(
    request: Request,
    form: NoticeForm,
    user: SysUserDetails = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return Result(data=await NoticeService(db).create(form, user.userId))


@router.put("/read-all", summary="全部已读")
async def read_all(
    user: SysUserDetails = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await NoticeService(db).read_all(user.userId)
    return Result(data=None)


@router.put("/{notice_id}", summary="更新通知", dependencies=[Depends(require_perm("sys:notice:update"))])
@operation_log(module=LogModuleEnum.NOTICE, action_type=ActionTypeEnum.UPDATE, title="修改通知")
async def update_notice(
    request: Request,
    notice_id: int,
    form: NoticeForm,
    user: SysUserDetails = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return Result(data=await NoticeService(db).update(notice_id, form, user.userId))


@router.get("/{notice_id}/form", summary="通知表单数据", dependencies=[Depends(require_perm("sys:notice:update"))])
async def get_notice_form(notice_id: int, db: AsyncSession = Depends(get_db)):
    return Result(data=await NoticeService(db).get_notice_form(notice_id))


@router.put("/{notice_id}/publish", summary="发布通知", dependencies=[Depends(require_perm("sys:notice:publish"))])
@operation_log(module=LogModuleEnum.NOTICE, action_type=ActionTypeEnum.UPDATE, title="发布通知")
async def publish_notice(
    request: Request,
    notice_id: int,
    user: SysUserDetails = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    notice_vo, targets = await NoticeService(db).publish(notice_id, user.userId)
    # 仅推送给在线的目标用户
    online = set(await get_online_users())
    for _uid, uname in targets:
        if uname in online:
            await send_to_user(
                uname,
                NOTICE_CHANGED,
                {"noticeId": str(notice_vo["id"]), "action": "published"},
            )
    return Result(data=None)


@router.put("/{notice_id}/revoke", summary="撤回通知", dependencies=[Depends(require_perm("sys:notice:revoke"))])
@operation_log(module=LogModuleEnum.NOTICE, action_type=ActionTypeEnum.UPDATE, title="撤回通知")
async def revoke_notice(
    request: Request,
    notice_id: int,
    user: SysUserDetails = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    nid = await NoticeService(db).revoke(notice_id)
    await broadcast(TOPIC_NOTICE, NOTICE_CHANGED, {"noticeId": str(nid), "action": "revoked"})
    return Result(data=None)


@router.delete("/{ids}", summary="删除通知", dependencies=[Depends(require_perm("sys:notice:delete"))])
@operation_log(module=LogModuleEnum.NOTICE, action_type=ActionTypeEnum.DELETE, title="删除通知")
async def delete_notices(
    request: Request,
    ids: str,
    user: SysUserDetails = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    count = await NoticeService(db).delete(ids)
    return Result(data=count)
