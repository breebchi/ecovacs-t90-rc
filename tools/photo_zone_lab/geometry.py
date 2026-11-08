"""Millimetre camera/marker/floor geometry; no robot I/O."""
import math
import cv2
import numpy as np


def _numbers(value, name):
    raw=np.asarray(value, dtype=object)
    if any(isinstance(x,(bool,np.bool_)) or not isinstance(x,(int,float,np.number)) for x in raw.flat):
        raise ValueError(f'{name} must contain numbers, not booleans')
    result=np.asarray(value,dtype=float)
    if not np.isfinite(result).all(): raise ValueError(f'{name} must be finite')
    return result


def validate_transform(value, name='transform'):
    T=_numbers(value,name)
    if T.shape!=(4,4) or not np.allclose(T[3],[0,0,0,1],atol=1e-8):
        raise ValueError(f'{name} must be a homogeneous 4x4 matrix')
    R=T[:3,:3]
    if not np.allclose(R.T@R,np.eye(3),atol=1e-6) or not np.isclose(np.linalg.det(R),1,atol=1e-6):
        raise ValueError(f'{name} must contain a proper orthonormal rotation')
    return T


def validate_camera(profile,image_size=None):
    if not isinstance(profile,dict): raise ValueError('Camera profile must be an object')
    dims=_numbers([profile.get('width'),profile.get('height')],'Camera dimensions')
    if any(x<=0 or x!=int(x) for x in dims): raise ValueError('Camera dimensions must be positive integers')
    if image_size is not None and tuple(dims)!=tuple(image_size):
        raise ValueError('Image dimensions differ from camera profile; export the original unrotated, uncropped photo')
    if profile.get('orientation',1)!=1 or profile.get('cropped',False):
        raise ValueError('Rotated/cropped pixels require correspondingly calibrated intrinsics')
    K=_numbers(profile.get('K'),'K')
    if K.shape!=(3,3) or K[0,0]<=0 or K[1,1]<=0 or abs(np.linalg.det(K))<1e-12 or not np.allclose(K[2],[0,0,1]) or abs(K[0,1])+abs(K[1,0])>1e-8:
        raise ValueError('K must be a nonsingular OpenCV camera matrix with positive focal lengths')
    d=_numbers(profile.get('distortion',[]),'Distortion').reshape(-1)
    if len(d) not in (0,4,5,8,12,14): raise ValueError('Unsupported OpenCV distortion coefficient count')
    if not profile.get('id') or not profile.get('provenance'): raise ValueError('Camera profile needs id and calibration provenance')
    return dict(profile,width=int(dims[0]),height=int(dims[1]),K=K.tolist(),distortion=d.tolist())


def validate_reference(profile):
    if not isinstance(profile,dict): raise ValueError('Reference profile must be an object')
    if profile.get('dictionary')!='DICT_6X6_250': raise ValueError('Reference requires DICT_6X6_250')
    marker=_numbers([profile.get('marker_id')],'Marker ID')[0]
    side=_numbers([profile.get('side_mm')],'Marker side')[0]
    if marker!=int(marker) or not 0<=marker<250 or side<=0: raise ValueError('Invalid marker ID or measured black-square side')
    T=validate_transform(profile.get('T_robot_marker'),'T_robot_marker')
    if not profile.get('id') or not profile.get('provenance'): raise ValueError('Reference needs id and mounting provenance')
    return dict(profile,marker_id=int(marker),side_mm=float(side),T_robot_marker=T.tolist())


def project_floor(pixels,camera,T_map_camera):
    c=validate_camera(camera); T=validate_transform(T_map_camera,'T_map_camera')
    p=_numbers(pixels,'Pixels')
    if p.ndim!=2 or p.shape[1]!=2 or not len(p): raise ValueError('Pixels must be a nonempty Nx2 array')
    if np.any(p<0) or np.any(p[:,0]>=c['width']) or np.any(p[:,1]>=c['height']): raise ValueError('Pixels must lie inside the original image')
    if T[2,3]<=0: raise ValueError('Camera must be above the map floor')
    rays=cv2.undistortPoints(p.reshape(-1,1,2),np.array(c['K']),np.array(c['distortion'])).reshape(-1,2)
    directions=np.column_stack([rays,np.ones(len(rays))])@T[:3,:3].T
    if np.any(directions[:,2]>=-1e-9): raise ValueError('Selection meets the horizon or points away from the floor')
    distances=-T[2,3]/directions[:,2]
    points=T[:3,3]+distances[:,None]*directions
    if not np.isfinite(points).all() or np.any(distances<=0): raise ValueError('Invalid floor intersection')
    return points[:,:2].tolist()


def _marker_points(side):
    h=side/2
    return np.array([[-h,h,0],[h,h,0],[h,-h,0],[-h,-h,0]],dtype=float)


def detect_alignment(image,camera,reference,T_map_robot):
    if not isinstance(image,np.ndarray) or image.ndim not in (2,3): raise ValueError('Image is not decoded')
    c=validate_camera(camera,(image.shape[1],image.shape[0])); ref=validate_reference(reference)
    robot=validate_transform(T_map_robot,'T_map_robot')
    dictionary=cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_6X6_250)
    corners,ids,_=cv2.aruco.ArucoDetector(dictionary).detectMarkers(image)
    matches=[] if ids is None else [i for i,x in enumerate(ids.flatten()) if x==ref['marker_id']]
    if len(matches)!=1: raise ValueError('Expected marker is missing or duplicated; show one complete marker with a white border')
    observed=corners[matches[0]].reshape(4,2).astype(float)
    object_points=_marker_points(ref['side_mm']); K=np.array(c['K']); distortion=np.array(c['distortion'])
    result=cv2.solvePnPGeneric(object_points,observed,K,distortion,flags=cv2.SOLVEPNP_IPPE_SQUARE)
    candidates=[]
    for r,t in zip(result[1],result[2]):
        R=cv2.Rodrigues(r)[0]; t=t.reshape(3)
        if np.any((object_points@R.T+t)[:,2]<=0): continue
        camera_marker=np.eye(4); camera_marker[:3,:3]=R; camera_marker[:3,3]=t
        world=robot@np.array(ref['T_robot_marker'])@np.linalg.inv(camera_marker)
        try: project_floor(observed,c,world)
        except ValueError: continue
        projected=cv2.projectPoints(object_points,r,t,K,distortion)[0].reshape(4,2)
        error=float(np.sqrt(np.mean(np.sum((projected-observed)**2,axis=1))))
        candidates.append((error,world))
    candidates.sort(key=lambda item:item[0])
    if not candidates or candidates[0][0]>3: raise ValueError('Marker alignment failed: excessive residual or invalid camera/floor orientation')
    if len(candidates)>1 and candidates[1][0]-candidates[0][0]<0.15:
        a,b=candidates[:2]
        if np.linalg.norm(a[1][:3,3]-b[1][:3,3])>30 or np.linalg.norm(a[1][:3,:3]-b[1][:3,:3])>0.04:
            raise ValueError('Ambiguous planar marker pose; retake from a more oblique angle with a larger visible marker')
    return {'status':'aligned','T_map_camera':candidates[0][1].tolist(),'corners':observed.tolist(),'reprojection_error_px':candidates[0][0],'candidate_count':len(candidates),'physical_accuracy':'unmeasured'}


def polygon_geometry(points):
    p=_numbers(points,'Polygon')
    if p.ndim!=2 or p.shape[1]!=2 or not 3<=len(p)<=256: raise ValueError('Polygon requires 3 to 256 vertices')
    if len(np.unique(p,axis=0))!=len(p): raise ValueError('Repeated polygon vertices are not allowed')
    def cross(a,b,c):
        u,v=b-a,c-a
        return float(u[0]*v[1]-u[1]*v[0])
    def on(a,b,c): return abs(cross(a,b,c))<1e-8 and np.all(c>=np.minimum(a,b)-1e-8) and np.all(c<=np.maximum(a,b)+1e-8)
    def intersects(a,b,c,d):
        x,y,z,w=cross(a,b,c),cross(a,b,d),cross(c,d,a),cross(c,d,b)
        return (x*y<0 and z*w<0) or on(a,b,c) or on(a,b,d) or on(c,d,a) or on(c,d,b)
    n=len(p)
    for i in range(n):
        previous,current,following=p[i-1],p[i],p[(i+1)%n]
        if abs(cross(previous,current,following))<1e-8 and float((current-previous)@(following-current))<0:
            raise ValueError('Adjacent polygon edges overlap')
    for i in range(n):
        for j in range(i+1,n):
            if j==i+1 or (i==0 and j==n-1): continue
            if intersects(p[i],p[(i+1)%n],p[j],p[(j+1)%n]): raise ValueError('Polygon crosses or touches itself')
    area=abs(float(np.sum(p[:,0]*np.roll(p[:,1],-1)-p[:,1]*np.roll(p[:,0],-1))))/2
    if area<=1e-8: raise ValueError('Polygon area must be nonzero')
    lo=p.min(axis=0); hi=p.max(axis=0); envelope=float(np.prod(hi-lo))
    return {'polygon_mm':p.tolist(),'envelope_mm':[[lo[0],lo[1]],[hi[0],lo[1]],[hi[0],hi[1]],[lo[0],hi[1]]],'polygon_area_mm2':area,'envelope_area_mm2':envelope,'extra_area_mm2':max(0,envelope-area)}


def synthetic_scene():
    """Rasterized marker and independent floor targets; every demo uses actual detection."""
    camera={'width':1400,'height':1000,'K':[[1100,0,700],[0,1100,500],[0,0,1]],'distortion':[0]*5,'id':'synthetic-camera-v1','provenance':'synthetic known pinhole'}
    marker=np.eye(4); marker[:3,3]=[35,-20,180]
    reference={'dictionary':'DICT_6X6_250','marker_id':0,'side_mm':240,'T_robot_marker':marker.tolist(),'id':'synthetic-mount-v1','provenance':'synthetic known mounting'}
    robot=np.eye(4); robot[:3,:3]=[[0,-1,0],[1,0,0],[0,0,1]]; robot[:3,3]=[1500,-600,0]
    center=np.array([600.,-850.,1250.]); target=np.array([35.,-20.,180.])
    forward=(target-center); forward/=np.linalg.norm(forward)
    right=np.cross(forward,[0,0,1]); right/=np.linalg.norm(right); down=np.cross(forward,right)
    robot_camera=np.eye(4); robot_camera[:3,:3]=np.column_stack([right,down,forward]); robot_camera[:3,3]=center
    camera_marker=np.linalg.inv(robot_camera)@marker
    r=cv2.Rodrigues(camera_marker[:3,:3])[0]; t=camera_marker[:3,3]
    corners=cv2.projectPoints(_marker_points(240),r,t,np.array(camera['K'],float),None)[0].reshape(4,2)
    aruco=cv2.aruco.generateImageMarker(cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_6X6_250),0,600)
    H=cv2.getPerspectiveTransform(np.array([[0,0],[599,0],[599,599],[0,599]],np.float32),corners.astype(np.float32))
    image=cv2.warpPerspective(aruco,H,(1400,1000),borderValue=255)
    # These targets are specified in map space, independent of inverse ray projection.
    expected=np.array([[1250,-800,0],[1700,-800,0],[1700,-250,0],[1250,-250,0]],float)
    map_camera=robot@robot_camera; camera_map=np.linalg.inv(map_camera)
    pixels=cv2.projectPoints(expected,cv2.Rodrigues(camera_map[:3,:3])[0],camera_map[:3,3],np.array(camera['K'],float),None)[0].reshape(-1,2)
    return {'image':image,'camera':camera,'reference':reference,'T_map_robot':robot.tolist(),'pixels':pixels.tolist(),'expected_floor':expected[:,:2].tolist()}


def checkerboard(columns=9,rows=6,pixels_per_square=100):
    """Return board with columns x rows INNER corners, surrounded by a white margin."""
    values=_numbers([columns,rows,pixels_per_square],'Checkerboard dimensions')
    if any(x!=int(x) or x<2 for x in values): raise ValueError('Checkerboard dimensions must be integers >= 2')
    image=np.full(((rows+3)*pixels_per_square,(columns+3)*pixels_per_square),255,np.uint8)
    for y in range(rows+1):
        for x in range(columns+1):
            if (x+y)%2==0:
                image[(y+1)*pixels_per_square:(y+2)*pixels_per_square,(x+1)*pixels_per_square:(x+2)*pixels_per_square]=0
    return image


def calibrate_camera(images,square_mm,columns=9,rows=6,profile_id='photo-calibration'):
    """Calibrate original, consistently oriented photos of one measured checkerboard."""
    square=float(_numbers([square_mm],'Checkerboard square size')[0])
    if square<=0: raise ValueError('Checkerboard square size must be positive')
    dimensions=_numbers([columns,rows],'Checkerboard dimensions')
    if any(x!=int(x) or x<3 for x in dimensions): raise ValueError('Checkerboard needs at least 3 x 3 inner corners')
    if len(images)<6: raise ValueError('Use at least six varied checkerboard photos')
    size=None; image_points=[]; signatures=[]
    for image in images:
        if not isinstance(image,np.ndarray) or image.ndim not in (2,3): raise ValueError('Calibration image is not decoded')
        current=(image.shape[1],image.shape[0])
        if size is not None and current!=size: raise ValueError('Calibration photos must have identical original dimensions')
        size=current
        gray=image if image.ndim==2 else cv2.cvtColor(image,cv2.COLOR_BGR2GRAY)
        found,corners=cv2.findChessboardCornersSB(gray,(columns,rows),flags=cv2.CALIB_CB_NORMALIZE_IMAGE)
        if not found: continue
        image_points.append(corners.astype(np.float32))
        normalized=corners.reshape(-1,2)/np.array(size)
        # Reject repeated views: translation, scale and perspective must vary across captures.
        signatures.append(normalized[[0,columns-1,-1,-columns]].flatten())
    if len(image_points)<6: raise ValueError('Fewer than six complete checkerboards detected; show every inner corner in varied photos')
    signatures=np.array(signatures)
    distinct=[]
    for signature in signatures:
        if all(np.linalg.norm(signature-other)>0.04 for other in distinct): distinct.append(signature)
    if len(distinct)<6 or max(np.linalg.norm(a-b) for a in signatures for b in signatures)<0.25:
        raise ValueError('Checkerboard views are too similar; vary board tilt, position and distance')
    object_points=np.zeros((columns*rows,3),np.float32)
    object_points[:,:2]=np.mgrid[0:columns,0:rows].T.reshape(-1,2)*square
    residual,K,d,rvecs,tvecs=cv2.calibrateCamera([object_points]*len(image_points),image_points,size,None,None)
    normals=[]
    for r in rvecs:
        normal=cv2.Rodrigues(r)[0][:,2]
        if all(math.degrees(math.acos(float(np.clip(normal@other,-1,1))))>8 for other in normals): normals.append(normal)
    if len(normals)<3: raise ValueError('Calibration needs at least three distinct board tilts; vary tilt as well as position')
    per_view=[]
    for observed,r,t in zip(image_points,rvecs,tvecs):
        predicted=cv2.projectPoints(object_points,r,t,K,d)[0]
        per_view.append(float(np.sqrt(np.mean(np.sum((predicted-observed)**2,axis=2)))))
    if not math.isfinite(residual) or residual>2:
        raise ValueError('Calibration residual exceeds 2 pixels; retake sharp varied photos without digital zoom')
    result={'id':profile_id,'width':size[0],'height':size[1],'K':K.tolist(),'distortion':d.flatten().tolist(),'provenance':'checkerboard photo calibration; physical accuracy unmeasured','calibration':{'square_mm':square,'inner_columns':columns,'inner_rows':rows,'valid_views':len(image_points),'rms_px':float(residual),'per_view_rms_px':per_view}}
    return validate_camera(result)
